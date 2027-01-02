#!/usr/bin/env python3
"""Generic compiled partitioned simulation: any partition of an RTL netlist becomes one
Verilator model per partition, run in parallel under a conservative runtime.

Flow (roadmap phases 2-3):
 1. Re-elaborate the design with tools/synth_word.sh (yosys word-level JSON) and check
    that it reproduces designs/netlists/<design>_rtl.net exactly, so partition files
    (one LP index per hdlpdes cell, from tools/partan.py or `hdlpdes --dump-partition`)
    map onto yosys cells one to one.
 2. Move every yosys cell to its partition (tools/cut.py): one flat module per
    partition, boundary signals become ports. Each module is verilated separately.
 3. Analyse each boundary output: the clocks of the flops / memory writes and the
    primary inputs in its combinational fan-in (its "support") tell when it can change.
    A combinational path may lead through a partition (it takes a phase of the time
    step, see 5.); a cycle of such paths between partitions is rejected.
 4. Generate a runtime. Per directed partition pair there is a channel carrying
    messages (time c, horizon h, packed boundary values): the sender publishes one at
    every time its outputs to that receiver can change, with h = the next such time.
    A partition may process time t once every input channel's horizon is >= t; values
    published at c < t are applied first (the receiver's flops at t sample pre-edge
    values, exactly as in the monolithic model). This is Chandy-Misra-Bryant with
    lookahead derived from the design's clocking; it never rolls back.
 5. Clocks made inside the design (dividers, latch-based gates, clock muxes, dynamic
    frequency scaling: anything digital, so their edges fall on primary clock edges)
    are traced to the primary clocks. Within a time step events have Verilator's order:
    flops on a divided clock update one iteration after the flops that make it and see
    their new values. So every boundary value has a phase (level, combinational depth)
    and a partition runs a step's phases in order, applying at each the step's messages
    of lower phases (see Split._channels). A clock a partition makes for its own logic
    is looped back through a channel to itself (Split._loopback), a clock mux whose
    output changes at several levels is duplicated into its users' partitions, and any
    unit that clocks its own registers with a clock it derives is expanded. A clock without
    a level of its own (a divider behind a clock mux whose select changes with the clock, a gate
    that depends on what it clocks) is left to Verilator's loop inside one eval
    (Split._free_loops). A value that follows clocks of several levels changes several times in a step; it is
    published after a lower level too if another partition samples it in between
    (Split._early_versions). Data inputs change after all clock events of a step; where
    that matters they have a level of their own (Split._late_inputs). If they make clock edges themselves
    (a clock that was not declared, the select of a clock mux), they are applied in an eval of their own (Split._pin_clocks).
    If they reset registers, a partition settles before the next clock edge (arst in Split._stepper).
 6. An asynchronous reset from another partition sets no phase: it is taken to change only
    while the design starts, when what follows it is in reset anyway. If one is asserted
    later, the run says so (what follows it reached other partitions one clock edge late);
    outputs can also differ in the very first cycles, while the design is in reset. With
    "exact_resets": true in the spec, or HDLPDES_EXACT_RESETS=1, a split follows resets
    like any other signal (tools/autosplit.py does so if the split is not exact without).
 7. Before the first clock edge every register has its start value (from its declaration or an
    initial block) and all logic has settled, also logic that follows a register of another
    partition: the runtime builds the partitions again until the values they send at the start
    do not change any more (startValues in the generated code).
 8. An eval settles changed inputs together with the new levels of the clocks, so a latch
    must have seen its data before the edge that closes it. The latch of a clock gate is
    closed when its data changes, and needs nothing; a latch that registers close (behind a
    divider) takes its data when these registers take theirs; a partition with others settles
    all of its logic before every clock edge (Split._latch_inputs).
 9. What cannot be simulated apart is refused, with the partitions that have to be one
    (Unsupported; tools/autosplit.py merges them): a combinational cycle through partitions, a
    latch that another partition closes in the moment its data changes, flip-flops that take a value from another
    partition at the clock edge that lets it through (from a latch that this edge opens, or a
    clock read as data, Split._level_ties), and clocks without a level of their own whose logic needs values
    of the same time step from another partition.

Stimulus, clock phases and reset are identical to tools/verilator_ref.py, so primary
outputs are compared cycle by cycle against monolithic Verilator.

usage:
  tools/gsplit.py xcheck <design> <partition> [cycles] [seed] [--threads ...]
  tools/gsplit.py bench  <design> <partition> [--threads 1,2,4] [--target-sec S] [--reps N]
  tools/gsplit.py info   <design> <partition>
  tools/gsplit.py profile <design> <partition> [cycles] [--threads N]   per-partition eval costs; with
                 HDLPDES_NBAGATE set, also picks gated or ungated evaluation per partition (nbagate.txt)
common options: --clock-ratio clk=2,clk_d1=3,...  --tag NAME (build directory name)
A run in which no partition gets on for HDLPDES_STALL seconds (60) says who waits for whom and ends with exit code 4.
xcheck runs a split twice, with and without recording its outputs (a run that records settles more), and compares a
checksum of everything the partitions publish (HDLPDES_SUM=1 prints it for any run).
<partition> is a partition file (one LP index per hdlpdes cell), `partan:ALGO:K` (run
tools/partan.py, e.g. partan:metis:4 or 'partan:band:row\\[(\\d+)\\]:4'), `hier:K`, or
`one` (every cell in one partition: the flow's overhead, no parallelism).
"""
import argparse
import collections
import concurrent.futures
import functools
import gzip
import hashlib
import json
import math
import os
import pickle
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verilator_ref as vr  # noqa: E402
import boundary  # noqa: E402
import cut  # noqa: E402
import icogate  # noqa: E402
import nbagate  # noqa: E402
import rtlil  # noqa: E402

ROOT = vr.ROOT
BUILD = os.path.join(ROOT, "build", "gsplit")
MODELS = os.path.abspath(os.environ.get("HDLPDES_MODELS") or os.path.join(os.path.dirname(BUILD), "models"))     # compiled partition models, by what they are made of (see Split.build)
ME = f"{os.uname().nodename}.{os.getpid()}"       # (for names of files that are not complete yet: nobody else uses them, on another computer neither)
VINC = vr.vinfo()[1]
CFLAGS = vr.CFLAGS
SEQ = {"$dff": ("Q", "CLK", "CLK_POLARITY")}
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")


def whole_name(x):
    "The signal that a name is a part of: foo of foo[7:4]."
    return re.sub(r"\[\d+:\d+\]$", "", x)


class Bdd:
    """Binary decision diagrams (0 and 1 are the constants) for small questions about control signals."""

    def __init__(self, most=20000):
        self.node, self.uniq, self.memo, self.most = [None, None], {}, {}, most       # node: (variable, value if 0, if 1)

    def make(self, v, lo, hi):
        if lo == hi:
            return lo
        if (v, lo, hi) not in self.uniq:
            if len(self.node) > self.most:
                raise OverflowError("too many nodes")
            self.uniq[(v, lo, hi)] = len(self.node)
            self.node.append((v, lo, hi))
        return self.uniq[(v, lo, hi)]

    def ite(self, f, g, h):
        "g where f, h elsewhere"
        if f < 2 or g == h:
            return g if f else h
        if (f, g, h) not in self.memo:
            v = min(self.node[x][0] for x in (f, g, h) if x > 1)
            lo, hi = ([x if x < 2 or self.node[x][0] != v else self.node[x][i] for x in (f, g, h)] for i in (1, 2))
            self.memo[(f, g, h)] = self.make(v, self.ite(*lo), self.ite(*hi))
        return self.memo[(f, g, h)]


def fresh(target, deps):
    "Whether the file target was written after all of deps. (Files that are written within a few ms of each other can have the same time: then it is not known.)"
    return os.path.exists(target) and all(os.path.getmtime(target) > os.path.getmtime(d) for d in deps)


VERBOSE = bool(os.environ.get("HDLPDES_VERBOSE"))
# Verilator threads per partition model (HDLPDES_VTHREADS): partitions and Verilator's own
# multithreading combined, e.g. 2 partitions x 2 threads on 4 cores; a list ("1,1,2")
# gives each partition its own count (the last entry for the rest)
_VT = [int(x) for x in os.environ.get("HDLPDES_VTHREADS", "1").split(",")]


def vthreads(p):
    return _VT[min(p, len(_VT) - 1)]


# Change gating (tools/nbagate.py, HDLPDES_NBAGATE): unset or 0 is off. Otherwise the split
# is built in a directory of its own (suffix _gated), every single-threaded partition model
# gets both evaluation paths, and the value picks one per partition at run time:
#   1  gated: a function runs if something it reads changed. Which functions are worth the
#      bookkeeping is decided at run time, by sampling: the others always run
#   0  Verilator's own code
#   2, 3  for comparisons: no function gated (with the gate's code), every function gated
# A list such as "0,1,1" gives one value per partition (the last entry for the rest); "auto"
# is the choice `profile` saved in the split's nbagate.txt (1 everywhere until then), also
# when the built binary runs without the variable. Partitions that a spec names in "ungated"
# are compiled without the gate in any case
NBAGATE = os.environ.get("HDLPDES_NBAGATE", "0") not in ("", "0")
EXACT_RESETS = os.environ.get("HDLPDES_EXACT_RESETS") == "1"      # see Split._trace
KEEP_BITS = int(os.environ.get("HDLPDES_KEEP") or 50_000)         # see Split._repeated
CHECK = "_check" if NBAGATE and nbagate.CHECK else ""      # models that check their gate after every eval (see nbagate.py)
GATESRC = [os.path.join(os.path.dirname(os.path.abspath(nbagate.__file__)), x) for x in ("nbagate.py", "regroup.py")] if NBAGATE else []
_T0 = __import__("time").time()


def log(msg):
    """Progress on stderr (HDLPDES_VERBOSE=1): large designs take minutes per step."""
    if VERBOSE:
        print(f"[{__import__('time').time() - _T0:7.1f}s] {msg}", file=sys.stderr, flush=True)


def sh(cmd, **kw):
    log("run " + " ".join(cmd)[:160])
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"command failed: {' '.join(cmd)[:300]}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
    return r.stdout


def write_if_changed(path, text):
    if not os.path.exists(path) or open(path).read() != text:
        open(path, "w").write(text)
    return path


HEADERS = [f"#include <{x}>" for x in ("atomic", "chrono", "cstdio", "cstdlib", "cstdint", "cstring", "string", "thread", "vector", "immintrin.h", "verilated.h",
                                       "sys/socket.h", "netinet/in.h", "netinet/tcp.h", "arpa/inet.h", "unistd.h", "poll.h", "sys/wait.h", "array",
                                       "algorithm", "numeric")]


_LIBRARY = {}


def library(cflags):
    """What is the same in all splits that are compiled with these flags, made once: Verilator's library, and a precompiled header
    (reading HEADERS takes longer than compiling the rest of a small runtime). Returns (compiler arguments, objects to link)."""
    if cflags not in _LIBRARY:
        flags, inc = ["-std=c++20", *cflags.split(), "-pthread"], ["-I", VINC, "-I", os.path.join(VINC, "vltstd")]
        h = hashlib.sha1("\n".join(flags + inc + HEADERS + [subprocess.run(["g++", "-v"], capture_output=True, text=True).stderr]).encode())
        for f in sorted(x for x in os.listdir(VINC) if x.endswith((".h", ".cpp"))):
            h.update(open(os.path.join(VINC, f), "rb").read())
        d = os.path.join(ROOT, "build", "vlrt", h.hexdigest()[:12])
        src = ("verilated.cpp", "verilated_threads.cpp")
        if not os.path.exists(d):
            t = f"{d}.{ME}"
            os.makedirs(t)
            try:
                open(os.path.join(t, "runtime.h"), "w").write("\n".join(HEADERS) + "\n")
                sh(["g++", *flags, *inc, "-x", "c++-header", "runtime.h", "-o", "runtime.h.gch"], cwd=t)
                for x in src:
                    sh(["g++", *flags[:2], *inc, "-c", os.path.join(VINC, x)], cwd=t)
                os.rename(t, d)
            except OSError:
                if not os.path.exists(d):        # (or somebody else has made it in the meantime)
                    raise
            finally:
                shutil.rmtree(t, ignore_errors=True)
        _LIBRARY[cflags] = [*flags, *inc, "-include", os.path.join(d, "runtime.h")], [os.path.join(d, x[:-3] + "o") for x in src]
    return _LIBRARY[cflags]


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


def hierarchy(design, contents=()):
    """Yosys elaboration of the design hierarchy (proc'd, not flattened), cached per design: the path of the JSON. contents: files with
    contents of memories in it that matter (see Split._contents)."""
    d = os.path.join(BUILD, design)
    hj = os.path.join(d, "hier.json")
    srcs = vr.sources(design)
    os.makedirs(d, exist_ok=True)
    ys = os.path.join(d, "hier.ys")
    dfl = "".join(f" -D{x}" for x in vr.defines(design))
    script = ("".join(f"read_verilog -sv{dfl} {f}\n" for f in srcs) +
              f"hierarchy -top {design}\nproc\nopt_clean\nmemory_collect\nwrite_json {hj}.tmp\n")
    if not (fresh(hj, [*srcs, *contents]) and os.path.exists(ys) and open(ys).read() == script):
        Elaborated.last = None                   # (the memory)
        # (under names of its own, and in this order: neither an interrupted run nor a second one beside this may leave the result of
        # one script with the text of another)
        t = f"{hj}.{ME}"
        try:
            open(t + ".ys", "w").write(script.replace(hj + ".tmp", t))
            sh(["yosys", "-q", "-s", t + ".ys"])
            open(t + ".ys", "w").write(script)
            if os.path.exists(ys):
                os.remove(ys)
            os.replace(t, hj)
            os.replace(t + ".ys", ys)
        finally:
            for x in (t, t + ".ys"):
                if os.path.exists(x):
                    os.remove(x)
    return hj


def elaborate(design):
    """(The path of the elaborated design, its modules)"""
    hj = hierarchy(design)
    return hj, rtlil.load(hj)["modules"]


def loose_outputs(mods, names=None):
    """Give constant bits on output ports of cells wires of their own, which nobody reads. They come from a net that
    has a constant as a second driver: Yosys gives all its readers the constant, but refuses an instance that is
    connected to one. names: the modules in which to do that (default: all). Returns their number."""
    n = 0
    for M in map(mods.__getitem__, names or mods):
        nb = None
        for c in M["cells"].values():
            t = c["type"]
            dirs = {pn: q["direction"] for pn, q in mods[t]["ports"].items()} if t in mods else c.get("port_directions", {})
            for pn, d in dirs.items():
                v = c["connections"].get(pn, ())
                if d != "output" or all(isinstance(x, int) for x in v):
                    continue
                if nb is None:
                    nb = 1 + max([x for q in [*M["netnames"].values(), *M["ports"].values()] for x in q["bits"] if isinstance(x, int)] +
                                 [x for q in M["cells"].values() for w in q["connections"].values() for x in w if isinstance(x, int)] + [1])
                for i, x in enumerate(v):
                    if not isinstance(x, int):
                        v[i], nb, n = nb, nb + 1, n + 1
    return n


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

def pname(name):
    """Port name of a trace item ("port" or "port#bit")."""
    return name.rsplit("#", 1)[0] if "#" in name else name


def pbits(con, name):
    """The connection bits a trace item ("port" or "port#bit") stands for."""
    if "#" in name:
        P, i = name.rsplit("#", 1)
        v = con.get(P, [])
        return v[int(i):int(i) + 1]
    return con.get(name, [])


def clock_bits(F, top):
    """Bits of the top module that reach a clock pin (flop or memory clock, latch enable,
    or such a pin inside an instance) through combinational cells: a clock or something
    that makes one. Each gets its own boundary port, so that a bus carrying
    several clocks (a clock manager's output struct) has one support per clock.
    An input port of a unit counts as a whole. A module that stays one in a unit (Split._repeated) is seen as if it were flattened."""
    mods = F["modules"]
    memo, drvs, pdir = {}, {}, {}

    def dirs(c):
        t = c["type"]
        if t not in mods:
            return c.get("port_directions", {})
        if t not in pdir:
            pdir[t] = {pn: q["direction"] for pn, q in mods[t]["ports"].items()}
        return pdir[t]

    def drivers(m):
        return {x: cn for cn, c in mods[m]["cells"].items() for pn, d in dirs(c).items() if d == "output"
                for x in c["connections"].get(pn, []) if isinstance(x, int)}

    def back(m, drv, todo):
        "The nets of module m that reach the nets todo through combinational cells."
        cells, mk, todo = mods[m]["cells"], set(), [x for x in todo if isinstance(x, int)]
        while todo:
            x = todo.pop()
            if x in mk:
                continue
            mk.add(x)
            if x not in drv:
                continue
            c = cells[drv[x]]
            t, con = c["type"], c["connections"]
            if t in SEQ_TYPES or t in mods and m == top:
                continue
            if t in mods:
                got = [con.get(pn, [])[i:i + 1] for q, d in dirs(c).items() if d == "output"
                       for k, y in enumerate(con.get(q, [])) if y == x for pn, i in follows(t, q, k)]
            else:
                got = [con.get(pn, []) for pn, d in dirs(c).items() if d == "input"]
            todo += [y for v in got for y in v if isinstance(y, int)]
        return mk

    def inputs(m, mk):
        return {(pn, i) for pn, q in mods[m]["ports"].items() if q["direction"] == "input" for i, x in enumerate(q["bits"]) if x in mk}

    def follows(m, pn, i):
        "The input bits of module m that bit i of its output pn follows, {(port, position)}."
        if (m, pn, i) not in memo:
            memo[m, pn, i] = set()
            if m not in drvs:
                drvs[m] = drivers(m)
            memo[m, pn, i] = inputs(m, back(m, drvs[m], mods[m]["ports"][pn]["bits"][i:i + 1]))
        return memo[m, pn, i]

    def pins(m):
        if m not in memo:
            memo[m] = set()
            memo[m] = inputs(m, marked(m))
        return memo[m]

    def marked(m):
        todo = []
        for c in mods[m]["cells"].values():
            t, con = c["type"], c["connections"]
            if t in mods and m == top:
                for pn in {pn for pn, _ in pins(t)}:
                    todo += con.get(pn, [])
            elif t in mods:
                for pn, i in pins(t):
                    todo += con.get(pn, [])[i:i + 1]
            elif t == "$mem_v2":
                todo += con.get("WR_CLK", []) + con.get("RD_CLK", [])
            elif t in SEQ_TYPES:
                todo += con.get("EN" if t in ("$dlatch", "$adlatch") else "CLK", [])
        return back(m, drivers(m), todo)
    return marked(top)


def start_values(T):
    """Registers that start with a value from their declaration or an initial block: Yosys has it on the names of nets. Here
    it goes with the cell, as attribute start (digits like those of Q, the highest first), since its nets change."""
    val = {}
    for q in T["netnames"].values():
        a = q.get("attributes", {}).get("init")
        val.update((x, b) for x, b in zip(q["bits"], reversed(a or "")) if b in "01" and isinstance(x, int))
    for c in T["cells"].values() if "1" in val.values() else ():
        if c["type"] in SEQ_TYPES and c["type"] != "$mem_v2":
            v = "".join(val.get(x, "x") for x in reversed(c["connections"]["Q"]))
            if "1" in v:
                c.setdefault("attributes", {})["start"] = v


def direct_outputs(T):
    """Primary outputs that no cell drives: a bit that is an input gets a buffer, for a partition to put it out. The others are 0."""
    ins = {x for q in T["ports"].values() if q["direction"] == "input" for x in q["bits"]}
    driven = {x for c in T["cells"].values() for pn, d in c["port_directions"].items() if d != "input" for x in c["connections"].get(pn, [])}
    nb = 1 + max([x for g in ("ports", "netnames") for q in T[g].values() for x in q["bits"] if isinstance(x, int)] +
                 [x for c in T["cells"].values() for v in c["connections"].values() for x in v if isinstance(x, int)], default=0)
    for pn, q in T["ports"].items():
        ix = [i for i, x in enumerate(q["bits"]) if q["direction"] == "output" and isinstance(x, int) and x not in driven]
        thru = [i for i in ix if q["bits"][i] in ins]
        if thru:
            w = f"{len(thru):b}"
            T["cells"][f"$thru${pn}"] = {"hide_name": 1, "type": "$pos", "parameters": {"A_SIGNED": "0", "A_WIDTH": w, "Y_WIDTH": w}, "attributes": {"keep": "1"},
                                         "port_directions": {"A": "input", "Y": "output"},
                                         "connections": {"A": [q["bits"][i] for i in thru], "Y": [*range(nb, nb + len(thru))]}}
        for i in ix:
            q["bits"][i] = "0"
        for i in thru:
            q["bits"][i], nb = nb, nb + 1


SEQ_TYPES = {"$dff", "$dffe", "$sdff", "$sdffe", "$sdffce", "$adff", "$adffe", "$aldff", "$aldffe",
             "$dffsr", "$dffsre", "$mem_v2", "$dlatch", "$adlatch", "$dlatchsr", "$sr"}


# inputs of flip-flops, latches and memories that say when they change, or that set them to a constant
CONTROL = {"CLK", "ARST", "SRST", "SET", "CLR", "RD_CLK", "RD_ARST", "RD_SRST", "WR_CLK"}


def settle(cells, units, assign, drv_of, ibits, no=(), more=()):
    """Adds to assign the partitions of the flip-flops, latches and memories between the units that have none yet: each goes where
    it leaves the fewest bits to send. A bit that it reads (through logic) counts twice, because it would be sent as a result of
    logic, late in the cycle; if several of them read it, each has its share. A bit of its own counts for every partition that
    reads it. Those without a connection to a placed unit are left out. no: partitions that get nothing; more: units to be placed
    in the same way."""
    seq = {cn for cn, c in cells.items() if cn not in units and c["type"] in SEQ_TYPES} | set(more)
    todo = [cn for cn in cells if cn in seq and cn not in assign]
    if not todo:
        return

    def sources(cn, most=20000):
        "The bits of units and state cells that cell cn reads: {bit: cell}."
        c, out, seen = cells[cn], {}, set()
        stack = list(ibits[cn]) if cn in units else [
            x for pn, v in c["connections"].items() if c["port_directions"][pn] != "output" and pn not in CONTROL
            and not (pn == "EN" and "latch" in c["type"]) for x in v if isinstance(x, int)]
        while stack and len(seen) < most:
            x = stack.pop()
            d = drv_of.get(x)
            if d is None or x in out:
                continue
            if d in units or d in seq:
                out[x] = d
            elif d not in seen:
                seen.add(d)
                stack += ibits[d]
        return out
    reads = {cn: {x: d for x, d in sources(cn).items() if d != cn} for cn in todo}
    shared = collections.Counter(x for r in reads.values() for x in r)
    readers = {cn: collections.defaultdict(set) for cn in todo}      # state cell -> its bit -> the cells that read it
    for cn in cells:
        if cn in units or cn in seq:
            for x, d in (reads[cn] if cn in reads else sources(cn)).items():
                if d in readers and d != cn:
                    readers[d][x].add(cn)

    def votes(cn):
        "{partition: the bits that are not sent if cn is there}, and how much of its connections that covers"
        v, n = collections.Counter(), len(readers[cn])
        for x, d in reads[cn].items():
            n += 2 / shared[x]
            if d in assign:
                v[assign[d]] += 2 / shared[x]
        for rd in readers[cn].values():
            v.update({assign[r] for r in rd if r in assign})
        known = sum(v.values()) / max(n, 1e-9)
        for q in no:
            v.pop(q, None)
        return v, known if v else 0.0

    def best(v):
        return min(v, key=lambda q: (-round(v[q], 6), q))
    rest = todo
    while rest:                                  # those with the best known neighbours first
        got = {cn: votes(cn) for cn in rest}
        now = {cn for cn, (v, known) in got.items() if known >= 0.5} or {cn for cn, (v, _) in got.items() if v}
        if not now:
            break
        assign.update((cn, best(got[cn][0])) for cn in now)
        rest = [cn for cn in rest if cn not in now]
    for _ in range(3):                           # (and again, now that all neighbours have a place)
        for cn in todo:
            v = votes(cn)[0]
            if v and v[assign[cn]] < v[best(v)] - 1e-6:
                assign[cn] = best(v)


def net_names(T, units):
    """What the source calls the flip-flops and latches between the units: {cell: (its shortest name of a net, the bit of the net
    that the cell's lowest bit is)}. (The cells' own names are numbers that depend on the version of Yosys.)"""
    low = {c["connections"]["Q"][0]: cn for cn, c in T["cells"].items() if cn not in units and c["type"] in SEQ_TYPES and c["connections"].get("Q")}
    out = {}
    for nm, v in T["netnames"].items():
        if not v.get("hide_name"):
            for i, x in enumerate(v["bits"]):
                if x in low:
                    out[low[x]] = min((nm, i), out.get(low[x], (nm, i)), key=lambda n: (len(n[0]), n))
    return out


def gate_latches(F, top, fixed):
    """Latches among the glue cells whose output reaches a clock pin through combinational logic: the latch of a clock
    gate that is no module of its own (one with a synchronizer inside is flattened). The latch changes while its clock is
    low, and the gate hides that. So the two belong together: apart, the clock input of a partition would seem to change at
    several levels of a time step."""
    la = [cn for cn, c in F["modules"][top]["cells"].items() if c["type"] in ("$dlatch", "$adlatch") and cn not in fixed]
    ck = clock_bits(F, top) if la else ()
    return {cn for cn in la if any(x in ck for x in F["modules"][top]["cells"][cn]["connections"]["Q"])}


def replicate(F, top, assign, fixed, dup=(), inner=(), played=()):
    """Cut only at registers: every combinational glue cell moves to the partitions of
    the registers / memories / unit instances its outputs reach through combinational
    logic, and is replicated (RepCut-style) when they lie in several partitions. Then
    no partition passes a value combinationally from one boundary to another through
    glue logic. Unit instances in `dup` and the latches of clock gates are treated the same
    way (copied whole, with their state, into every partition that reads them: every copy
    sees the same inputs, so all hold the same state). The cells `inner` come from a die that
    is taken apart: the partitions `played` get no copy of them, but what they put out, as the
    die did in the recording. Returns the number of replicas."""
    sys.setrecursionlimit(1000000)
    mods = F["modules"]
    T = mods[top]
    cells = T["cells"]

    def dirs(c):
        if c["type"] in mods:
            return {pn: q["direction"] for pn, q in mods[c["type"]]["ports"].items()}
        return c.get("port_directions", {})

    gates = gate_latches(F, top, fixed)

    def comb(cn):
        return cn in dup or cn in gates or (cn not in fixed and cells[cn]["type"] not in SEQ_TYPES and cells[cn]["type"] not in mods)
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
                if played and any(w in inner for w in comp):
                    out = {q for q in out if q not in played} or {assign[w] for w in comp}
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
    twins = collections.defaultdict(list)        # original bit -> [(partition, replica bit)]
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
                        twins[x].append((p, nb))
                        v.append(nb)
                        nb += 1
                    else:
                        v.append(x)
                c["connections"][pn] = v
        cells[name] = c
        assign[name] = p
    # the nets of a copy are called like those of the original: without a name, every bit would be a wire of its own
    for nm, q in list(T["netnames"].items()):
        new = {}
        for i, x in enumerate(q["bits"]):
            for p, y in twins.get(x, ()):
                new.setdefault(p, ["x"] * len(q["bits"]))[i] = y
        for p, v in new.items():
            T["netnames"][f"{nm}$rep{p}"] = {**q, "bits": v}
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
                o, i = conn_bit(c, op, oi), conn_bit(c, ip, ii)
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


def conn_bit(c, port, i):
    """Bit i of an instance's connection to port, or None (yosys keeps a connection
    narrower than its port when the source was narrower)."""
    b = c["connections"].get(port, [])
    return b[i] if i < len(b) else None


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
            o, i = conn_bit(c, op, oi), conn_bit(c, ip, ii)
            if isinstance(o, int) and isinstance(i, int) and o != i:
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

def replay_schedule(st, vt, R, mono=1.36e6, comb_act=0.2, cycles=60, fb=None):
    """Replay one partitioned run's cycles from its schedule structure (Split.predict):
    per partition the edge eval (main-clock work), then its phases in order (the first
    clocked phase carries the derived-clock work, every phase a fixed cost; combinational
    phases run with probability comb_act), then the falling-edge eval. An eval starts
    when its runtime thread (p % R) is free and the evals it waits for are done: the
    edge eval waits for its senders' previous cycle, a phase for the evals that publish
    the channels it needs, the falling edge for its senders' current cycle. Costs from
    tools/autopart.py's constants (A1, S2, O, SYNC), unit factors from fb. Returns
    (wall TSC per cycle, busy per partition)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import autopart
    fb = fb or {}
    k = st["k"]
    S2, O, A1 = autopart.S2, autopart.O, autopart.A1
    cost = {}
    for p in range(k):
        t = vt[p]
        wm = sum(w * fb.get(u, 1.0) * (1 - dr) for u, w, dr in st["units"][p])
        wd = sum(w * fb.get(u, 1.0) * dr for u, w, dr in st["units"][p])
        cost[(p, "e")] = A1 * wm * mono / S2[t]
        first = True
        for P, kind, _ in st["sched"][p]:
            if kind == "ck":
                cost[(p, tuple(P))] = O[t] + (A1 * wd * mono / S2[t] if first else 0.0)
                first = False
            else:
                cost[(p, tuple(P))] = O[t] * comb_act
        if first:                      # no clocked phase: derived work runs in the edge eval
            cost[(p, "e")] += A1 * wd * mono / S2[t]
        cost[(p, "f")] = O[t]
    busy = [sum(v for (q, _), v in cost.items() if q == p) for p in range(k)]
    thr = [0.0] * R
    prev = {(p, "f"): 0.0 for p in range(k)}
    phases = sorted({tuple(P) for p in range(k) for P, _, _ in st["sched"][p]})
    ends = []
    for _ in range(cycles):
        cur = {}

        def pub(src, ph):
            best = cur.get((src, "e"), 0.0)
            for P, _, _ in st["sched"][src]:
                if tuple(P) <= tuple(ph) and (src, tuple(P)) in cur:
                    best = max(best, cur[(src, tuple(P))])
            return best

        def run(p, key, start):
            s0 = max(start, thr[p % R])
            cur[(p, key)] = s0 + cost[(p, key)]
            thr[p % R] = cur[(p, key)]

        def last(p, d=None):
            # the sender's last eval of this time step before its falling edge: channels
            # that change only at rising edges have horizons covering the falling edge, so
            # no receiver waits for a sender's falling-edge eval
            d = cur if d is None else d
            return max(v for (q, key), v in d.items() if q == p and key != "f")
        for p in range(k):
            run(p, "e", max([last(a, prev) for a in st["srcs"][p] if prev.get((a, "e")) is not None] +
                            [prev[(p, "f")]]))
        for P in phases:
            for p in range(k):
                for Q, kind, need in st["sched"][p]:
                    if tuple(Q) == P:
                        run(p, P, max([pub(a, ph) for a, ph in need] + [last(p)]))
        for p in range(k):
            run(p, "f", max([last(a) for a in st["srcs"][p]] + [last(p)]))
            
        prev = cur
        ends.append(max(cur.values()))
    h = cycles // 2
    return (ends[-1] - ends[h]) / (cycles - 1 - h) + autopart.SYNC, busy


class Unsupported(SystemExit):
    """A split that the runtime cannot run. groups: partitions of the spec that would have to be one ([[partition]])."""

    def __init__(self, text, groups):
        super().__init__(text)
        self.groups, self.loops = groups, set()          # (loops: see Split._free_loops)


def of_ports(f):
    """For functions about the ports of a module. In the module of a unit nothing changes from round to round: what they found out
    about it stays (Split.known, see _flatten). So they must not look at anything outside of the module, except self.exact_resets."""
    name = f.__name__

    @functools.wraps(f)
    def g(self, m, *a):
        known = self.known.get(m)
        if known is None:
            return f(self, m, *a)
        if (name, *a) not in known:
            known[(name, *a)] = f(self, m, *a)
        return known[(name, *a)]
    return g


class Loop:
    """A looped-back clock of a partition (see Split._loops): its level, the cells and units that it clocks, its input port, the
    input ports they take values from, and the clock ports of the registers that give latches their data which its registers close.
    made: the sequential cells and units that make the clock, and the input ports that it follows at once; resets: those that do so
    only through an asynchronous reset."""

    def __init__(self, level, cells, port, reads, shut):
        self.level, self.cells, self.port, self.reads, self.shut = level, cells, port, reads, shut
        self.src, self.loops = set(), set()              # sequential cells and units, and looped-back clocks, whose values they take
        self.made, self.resets = (set(), set()), (set(), set())


class Elaborated:
    """The modules of the elaborated design (for a chip, this is gigabytes), and what does not depend on where it is cut: it is the
    same in every round, and for all splits of the design that this process analyses."""
    last = None

    def __init__(self, key):
        self.key, self.mods, self.loose = key, None, 0
        self.flat = {}                           # module of a unit -> (what is in it, the module, loose outputs, what is known about
        self.below, self.auto = {}, None         # its ports without and with exact_resets), see Split._flatten; module -> it and
        self.often = None                        # the modules in it; see rtlil.dump; see Split._repeated


class Split:
    """Partitioned design: modules, ports, channels, stimulus and output maps."""
    known = {}                                   # module of a unit -> what is known about its ports (see of_ports)

    def __init__(self, design, spec, tag=None, mode="auto", replicate=True, expand_comb=False, dup_max=0.02,
                 trace=False, seed=None):
        self.design, self.mode, self.replicate, self.expand_comb = design, mode, replicate, expand_comb
        self.seed = seed or os.environ.get("HDLPDES_SEED_FROM")
        self.trace = trace                       # record every eval (tools/autosplit.py)
        self.exact_resets, self.whole = EXACT_RESETS, False
        self.ungated, self.built_in = [], []
        self.records, self.play, self.played = False, None, {}     # see boundary.py
        self.dup_max = dup_max
        self.notes = []
        n = len((vr.definition(design) or {"clocks": ()})["clocks"])
        if n > 32:
            sys.exit(f"{design} has {n} clock inputs, and the runtime can only handle 32 (two bits for the edges of each, in a word)")
        if spec.endswith(".json") and ":" not in spec:
            spec = "inst:" + spec                # (partitions of flat netlists are .part files)
        if spec.startswith(("inst:", "ipart:")):
            self._init_inst(design, spec, tag)
            self._check_mixed()
            self._write_verilog()
            return
        d = prepare(design)
        yj = rtlil.load(os.path.join(d, "y.json"))
        mod = yj["modules"][design]
        ncells = sum(1 + int(c["parameters"]["RD_PORTS"], 2) if c["type"] == "$mem_v2" else 1
                     for c in mod["cells"].values())
        part = load_partition(design, spec, ncells)
        tag = tag or re.sub(r"[^A-Za-z0-9_]+", "_", spec if ":" in spec else
                            os.path.basename(spec).replace(".part", ""))
        self.dir = os.path.join(d, f"{tag}_{mode}" + vr.vtag() + ("_gated" if NBAGATE else "") + ("_xrst" if EXACT_RESETS else "")) + CHECK
        os.makedirs(self.dir, exist_ok=True)
        tj = self._tag_rtl(part) if mode in ("rtl", "auto") else None
        if tj is None:
            self.mode = mode = "netlist"
            tj = self._tag_netlist(yj, mod, part)
        else:
            self.mode = mode = "rtl"
        self._finish(*tj)
        self._check_mixed()
        self._write_verilog()

    def _init_inst(self, design, spec, tag):
        """inst:FILE (JSON {"units": {instance path: partition}}) or ipart:ALGO:K.
        Optional keys (tools/autosplit.py writes them): "glue" {net or @instance path: partition} places the
        flip-flops and memories of flattened instances (net[i]: the one whose lowest bit is bit i of the net), "expand" {instance: partition} flattens further instances,
        "dup" [instance] copies clock-making instances into every partition that uses them, "rates" FILE (relative to
        the spec) says how often the signals change, for the change gate (see _rates), "ungated" [partition]: these do without
        the gate's code (see NBAGATE), "exact_resets" true: see _trace.
        "record" true: a run can record what crosses the cuts (HDLPDES_RECORD=DIR). "play" {"from": the build directory of such a split,
        "parts": {partition: the partition in the spec of that split}}: these are not simulated, but send what they sent in the recording
        HDLPDES_PLAY=DIR (default: the directory rec in "from"). They have to hold the same as there. See boundary.py.
        "whole" true (always with "play"): a unit stays one if other instances of its module are opened. Otherwise all of them are."""
        if spec.startswith("ipart:"):
            algo, _, k = spec[6:].rpartition(":")
            spec = "inst:" + ipart_partition(design, algo, int(k))
        f = spec[5:]
        sj = json.load(open(f))
        units = {P: int(q) for P, q in sj["units"].items()}
        self.la_decl = sj.get("lookahead", [])
        self.exact_resets |= bool(sj.get("exact_resets"))
        self.ungated = sj.get("ungated", [])     # (in the numbers of the spec)
        self.records, self.play = bool(sj.get("record")), sj.get("play")
        if self.play:
            self.play = dict(self.play, **{"from": os.path.join(os.path.dirname(os.path.abspath(f)), self.play["from"])})
        self.whole = bool(sj.get("whole") or self.play)
        self.ratefile = os.path.join(os.path.dirname(os.path.abspath(f)), sj["rates"]) if sj.get("rates") else None
        self.glue_spec = {P: int(q) for P, q in sj.get("glue", {}).items()}
        tag = tag or re.sub(r"[^A-Za-z0-9_]+", "_", os.path.basename(f).replace(".json", ""))
        self.dir = os.path.join(BUILD, design, f"{tag}_inst" + (f"_d{round(100 * self.dup_max, 2):g}"
                                                                if self.expand_comb else ""))
        ungated = self.dir
        # a gated build, and a build with another Verilator, have directories of their own
        self.dir += vr.vtag() + ("_gated" if NBAGATE else "") + ("_xrst" if EXACT_RESETS else "") + ("_trace" if self.trace else "") + CHECK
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
        expand, dup, keep, rounds = {P: int(q) for P, q in sj.get("expand", {}).items()}, set(sj.get("dup", [])), set(), 0
        if dup:
            self.clock_dup = set(dup)
        if expand:
            self.cascade_expanded = set(expand)
        # the sets of an earlier run on this spec are a starting point (each round
        # re-elaborates the whole design); expanding or duplicating more than needed is
        # still exact, and the loop below adds whatever is still missing
        seedf = os.path.join(self.dir, "rounds.json")
        if self.dir != ungated and not os.path.exists(seedf) and os.path.exists(os.path.join(ungated, "rounds.json")):
            shutil.copy(os.path.join(ungated, "rounds.json"), seedf)   # (used below if its key matches)
        seedkey = [[units, self.glue_spec, sj.get("expand", {}), sj.get("dup", [])] if len(set(sj) & {"glue", "expand", "dup"})
                   else units, self.expand_comb, self.dup_max, [os.path.getmtime(x) for x in vr.sources(design)]]
        # seed (or HDLPDES_SEED_FROM) is the build directory of another spec of the same design. Its sets are a start too, since
        # the same clock managers expand and the same ports split; each expanded instance goes to the partition of its
        # nearest unit in this spec. So are those of other units (tools/autosplit.py merges some, or chooses them again)
        def related(sd, src):
            nonlocal expand, dup, keep
            if (sd.get("key") or [None] * 4)[1:] != seedkey[1:]:
                return log(f"not seeded from {src}: made from other sources or with other options")

            def part_of(P, old):
                while P:
                    if P in units:
                        return units[P]
                    P = P.rpartition(".")[0]
                return old if old in units.values() and not self.trace else None
            more = {P: part_of(P, q) for P, q in dict(sd["expand"]).items()}
            expand = {**{P: q for P, q in more.items() if q is not None}, **expand}
            dup, keep = dup | set(sd["dup"]), set(sd["keep"])
            self.clock_dup = set(sd["clock_dup"]) | getattr(self, "clock_dup", set())
            self.cascade_expanded = {P for P in sd["cascade_expanded"] if P in expand} | getattr(self, "cascade_expanded", set())
            self.bitsplit = sd.get("bitsplit", {})
            log(f"seeded from {src} (another spec): {len(expand)} expanded, {len(dup)} duplicated")
        sd = json.load(open(seedf)) if os.path.exists(seedf) else {}
        if os.environ.get("HDLPDES_NO_SEED"):
            pass
        elif sd.get("key") == seedkey:
            expand, dup, keep = dict(sd["expand"]), set(sd["dup"]), set(sd["keep"])
            self.clock_dup = set(sd["clock_dup"])
            self.cascade_expanded = set(sd["cascade_expanded"])
            self.bitsplit = sd.get("bitsplit", {})
            log(f"seeded from {seedf}: {len(expand)} expanded, {len(dup)} duplicated")
        elif sd and self.trace:
            related(sd, seedf)
        elif self.seed and os.path.exists(os.path.join(self.seed, "rounds.json")):
            related(json.load(open(os.path.join(self.seed, "rounds.json"))), self.seed + "/rounds.json")

        def save(**more):
            "The sets as they are now. (After every round: an analysis that is stopped or fails goes on from there the next time.)"
            json.dump({"key": seedkey, "expand": expand, "dup": sorted(dup), "keep": sorted(keep), "clock_dup": sorted(getattr(self, "clock_dup", ())),
                       "cascade_expanded": sorted(getattr(self, "cascade_expanded", ())), "bitsplit": getattr(self, "bitsplit", {}), **more},
                      open(seedf + ".new", "w"))
            os.replace(seedf + ".new", seedf)
        own = tot = None
        while True:
            self.notes = []
            log(f"round {rounds}: {len(expand)} expanded, {len(dup)} duplicated")
            self._finish(*self._tag_inst(units, expand, dup))
            # a unit that derives clocks and clocks its own logic with them (a clock
            # manager) is expanded, so that _loopback can cut its clocks at the root
            cas = {P: q for P, q in self._cascade_units().items() if P not in expand}
            # a clock that changes at several levels of a time step (a clock mux whose
            # select changes with the clocks) cannot cross a partition boundary: the unit
            # that makes it is duplicated into the partitions that use it
            mx, mxe = self._mixed_units()
            mx -= dup
            mxe = {P: q for P, q in mxe.items() if P not in expand}
            log(f"cascade units {sorted(cas)[:6]}, mixed-clock units {sorted(mx)[:6]} (expand "
                f"{sorted(mxe)[:6]}), mixed clocks {getattr(self, 'mixedck', [])[:4]}")
            if VERBOSE and getattr(self, "mixedck", None):
                a, pn, b = self.mixedck[0]
                log(f"  first: p{a}.{pn} -> p{b}, phase {self.port_phase.get((a, pn))}, lmin "
                    f"{self.port_lmin.get((a, pn))}, support {sorted(map(str, self.support[(a, pn)]))[:8]}; "
                    f"{self._netdesc(a, pn)}")
                seen, todo = set(), [(a, pn)]
                while todo and len(seen) < 6:          # the chain of boundary values it follows
                    n = todo.pop()
                    if n in seen:
                        continue
                    seen.add(n)
                    deps = [r[4] for it in self.support[n] if it[0] in ("bnd", "ckbnd")
                            for r in self.pin[n[0]] if r[0] == "bnd" and r[1] == it[1]]
                    log(f"    p{n[0]}.{n[1]}: phase {self.port_phase.get(n)}, lmin {self.port_lmin.get(n)}, "
                        f"support {sorted(map(str, self.support[n]))[:6]}, from {deps[:4]}; {self._netdesc(*n)}")
                    todo += deps
            if (mx or mxe) and rounds < 16:
                dup |= mx
                expand.update(mxe)
                self.clock_dup = getattr(self, "clock_dup", set()) | mx
                self.cascade_expanded = getattr(self, "cascade_expanded", set()) | set(mxe)
                rounds += 1
                save()
                continue
            if cas and rounds < 16:
                expand.update(cas)
                self.cascade_expanded = getattr(self, "cascade_expanded", set()) | set(cas)
                rounds += 1
                save()
                continue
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
            save()
        # boundary ports split by per-bit support, until no port needs splitting further
        # (a split output can make its readers' outputs splittable in turn)
        self.bitsplit = getattr(self, "bitsplit", {})
        if not os.environ.get("HDLPDES_NO_BITSPLIT"):
            for _ in range(4):
                sp = self._merge_splits(self.bitsplit, self._bit_splits())
                if sp == self._merge_splits(self.bitsplit, {}):
                    break
                self.bitsplit = sp
                save()
                log(f"bit split: {len(sp)} driver port(s)")
                self.notes = []
                self._finish(*self._tag_inst(units, expand, dup))
        # loopback cuts that change nothing can be dropped (each costs an eval() per edge)
        # (decided on the analysis with every loopback in place: which ones may go
        # depends on what the others clock). Opt-in (HDLPDES_PRUNE_LOOPBACKS=1): dropping
        # moves the derived-clock work into the edge eval, which other partitions' evals
        # wait for; on Earl Grey every split ran faster with the loopbacks kept
        self.noloop, self.cyclic = set(), set()
        while self._free_loops():
            self.notes = []
            self._finish(*self._tag_inst(units, expand, dup))
        if self.noloop:
            self.notes.append(f"{len(self.noloop)} derived clock(s) not looped back: some have no level of their own (a clock multiplexer or "
                              "gate whose control changes with the clock), or close a latch in the moment in which its data changes")
        elif os.environ.get("HDLPDES_PRUNE_LOOPBACKS") and not os.environ.get("HDLPDES_ALL_LOOPBACKS") \
                and not os.environ.get("HDLPDES_NO_LOOPBACK"):
            nl = self._loops_unneeded()
            if nl:
                self.noloop = nl
                log(f"loopbacks not needed: {len(nl)}")
                self.notes = []
                self._finish(*self._tag_inst(units, expand, dup))
                self.notes.append(f"{len(self.noloop)} derived clock(s) not looped back (nothing they clock "
                                  "samples a value that changes earlier in the time step)")
        if self.bitsplit:
            self.notes.append(f"split {len(self.bitsplit)} boundary driver port(s) by per-bit support")
        save(noloop=sorted(self.noloop))
        cd = getattr(self, "clock_dup", set())
        if cd:
            self.notes.insert(0, f"duplicated {len(cd)} clock-making instance(s) into their users' partitions: "
                                 f"{', '.join(sorted(cd)[:4])}")
        dup = dup - cd
        ce = getattr(self, "cascade_expanded", set())
        if ce:
            self.notes.insert(0, f"expanded {len(ce)} instance(s) that derive clocks for their own logic: "
                                 f"{', '.join(sorted(ce)[:4])}")
        expand_all = dict(expand)
        expand = {P: q for P, q in expand.items() if P not in ce}
        if expand or dup or keep:
            self.notes.insert(0, f"combinational paths between partitions: expanded {len(expand)} wrapper "
                                 f"instance(s), duplicated {len(dup)} instance(s), kept {len(keep)} "
                                 f"({rounds} round(s))" + (f"; kept: {', '.join(sorted(keep)[:4])}" if keep else ""))
        self.expanded, self.duplicated, self.kept, self.expand_all = expand, dup | cd, keep, expand_all
        if self.play:
            of = boundary.Recording(self.play["from"]).parts
            self.played = {self.unit_of[int(q)]: of[x] for q, x in self.play["parts"].items() if int(q) in self.unit_of}

    def _finish(self, F, single, split):
        """Cut the design F (it is used up), whose cells have the names of their partitions, and find out what crosses the
        cuts. single, split: which boundary bits get ports of their own (see cut.cut)."""
        design = self.design
        try:
            self.post = cut.cut(F, design, single, split)
        except cut.Shared as e:
            raise self._unsupported(str(e), *[[int(q[1:]) for q in g] for g in e.groups]) from None
        self._drop_dead()
        self.k = len(self.post["modules"][design]["cells"])
        self.ins, self.outs, self.clocks, self.reset = vr.ports(design)
        self._memo, self._minfo, self._amemo, self._nmemo, self._ckmemo, self._lmemo = {}, {}, {}, {}, {}, {}
        self._cdmemo = {}
        self._cklmemo = {}
        if os.environ.get("HDLPDES_NO_LOOPBACK") is None:
            self._loopback()
        self._analyse()
        # whether there are resets from other partitions that are not followed (see 6. above)
        self.laxreset = not self.exact_resets and any(r[0] == "bnd" and r[1] in self._asyncports(f"{self.design}_p{p}") for p in range(self.k) for r in self.pin[p])

    def _drop_dead(self):
        "Renumber the partitions if some of them have no cell left (units whose outputs nobody reads)."
        top = self.post["modules"][self.design]
        num = {cn: int(re.search(r"_p(\d+)$", c["type"]).group(1)) for cn, c in top["cells"].items() if re.search(r"_p\d+$", c["type"])}
        live = sorted(num.values())
        if live == list(range(len(live))):
            return
        rr = {p: i for i, p in enumerate(live)}
        ren = {top["cells"][cn]["type"]: re.sub(r"\d+$", str(rr[p]), top["cells"][cn]["type"]) for cn, p in num.items()}
        dead = {f"{self.design}_p{p}" for p in range(max(live) + 1) if p not in rr}
        self.post["modules"] = {ren.get(m, m): v for m, v in self.post["modules"].items() if m in ren or m not in dead and m not in ren.values()}
        for cn in num:
            top["cells"][cn]["type"] = ren[top["cells"][cn]["type"]]
        if hasattr(self, "unit_part"):
            n = sum(p not in rr for p in self.unit_part.values())
            self.unit_part = {P: rr[p] for P, p in self.unit_part.items() if p in rr}
            self.unit_of = {q: rr[p] for q, p in self.unit_of.items() if p in rr}
            self.glue_seq = {cn: rr[p] for cn, p in self.glue_seq.items() if p in rr}
            self.notes.append(f"{len(dead)} partition(s) without a used output dropped ({n} unit(s))")

    def _tag_netlist(self, yj, mod, part):
        """Netlist mode: every yosys word-level cell goes to its partition (exact, but
        the partitions are compiled from a flat netlist, which Verilator runs slower)."""
        renum = {p: i for i, p in enumerate(sorted(set(part)))}
        ci = 0
        start_values(mod)
        for c in mod["cells"].values():
            n = 1 + int(c["parameters"]["RD_PORTS"], 2) if c["type"] == "$mem_v2" else 1
            # a memory goes with its (majority) read ports, so that only its write port
            # signals cross a boundary: they are sampled at the write clock edge, like a
            # flop's inputs, while a read across a boundary would be combinational
            own = part[ci + 1:ci + n] or part[ci:ci + 1]
            c.setdefault("attributes", {})["submod"] = f"p{renum[collections.Counter(own).most_common(1)[0][0]]}"
            ci += n
        old = set(mod["cells"])
        direct_outputs(mod)
        for cn in mod["cells"].keys() - old:
            mod["cells"][cn]["attributes"]["submod"] = "p0"
        return yj, (), None

    def _elaborate(self):
        hj = hierarchy(self.design, self.built_in)
        key = (hj, os.path.getmtime(hj))
        if not Elaborated.last or Elaborated.last.key != key:
            Elaborated.last = None               # (the memory first)
            Elaborated.last = Elaborated(key)
        E = Elaborated.last
        if not E.mods:
            E.mods = rtlil.load(hj)["modules"]
            E.loose = loose_outputs(E.mods)
        return E

    def _repeated(self):
        """The modules that the design has in several places and that are large: one that stays a module saves KEEP_BITS bits of netlist. 50 copies
        have to be enough for that, so a clock gate does not count, however many there are."""
        E = self._elaborate()
        if E.often is None:
            M, kids, n, size, todo = E.mods, {}, collections.Counter(), {}, [self.design]
            while todo:                          # (n: places in the text of the design, not instances)
                m = todo.pop()
                if m not in kids:
                    kids[m] = collections.Counter(c["type"] for c in M[m]["cells"].values() if c["type"] in M)
                    n.update(kids[m])
                    todo += kids[m]
            E.often = set()

            def bits(m):                         # (of its netlist, without the modules that stay)
                if m not in size:
                    size[m] = sum(len(v) for c in M[m]["cells"].values() for v in c["connections"].values()) + \
                        sum(len(q["bits"]) for q in M[m]["netnames"].values()) + sum(k * bits(t) for t, k in kids[m].items())
                    if m != self.design and size[m] * min(n[m] - 1, 50) >= KEEP_BITS:
                        E.often.add(m)
                        size[m] = 0
                return size[m]
            bits(self.design)
        return E.often

    def _flatten(self, H, unit_types, unread):
        """The design H as one module, by Yosys, and next to it the modules of the units: ({"modules"}, see loose_outputs). unread:
        instances that have to stay, [(module, cell)].

        A module of a unit is the same in every round, as long as the same units are in it: nothing outside has to do with it. So
        it goes through Yosys once, and after that only has its ports there. In a chip, all but one or two of 100 MB are in them.

        A large module that is in several places (_repeated) stays a module in the units as well. Otherwise a unit would have the same
        netlist as often as it has the module: in OpenPiton, 32 copies of one memory were 88% of everything."""
        E = self._elaborate()
        flat = E.flat
        opened, todo = {self.design}, [self.design]
        while todo:                              # (what is opened above the units becomes part of the design)
            new = {c["type"] for c in H[todo.pop()]["cells"].values() if c["type"] in H} - unit_types - opened
            opened |= new
            todo += new
        unit_types = unit_types | self._repeated() - opened
        fj, tj, kj, ys = (os.path.join(self.dir, x) for x in ("flat.json", "top.json", "keep.il", "flat.ys"))

        def below(m):
            if m not in E.below:
                E.below[m] = {m}.union(*[below(t) for t in {c["type"] for c in H[m]["cells"].values()} if t in H])
            return E.below[m]

        def on(t):
            return below(t) & unit_types, {x for x in unread if x[0] in below(t)}
        mods = {t: flat[t][1] for t in unit_types if t in flat and flat[t][0] == on(t)}
        key = (frozenset(unit_types), frozenset(unread), tuple(c["type"] for c in H[self.design]["cells"].values()))
        if getattr(self, "flatkey", None) == key:        # (a later round often flattens the same instances)
            F = rtlil.load(tj)
            F["modules"].update(mods)
        else:
            need, todo, kept = {self.design}, [self.design], {}
            while todo:
                for t in {c["type"] for c in H[todo.pop()]["cells"].values()} - need:
                    if t in H:
                        need.add(t)
                        todo += [t] * (t not in mods)

            def module(t):
                m, a = H[t], dict(H[t].get("attributes", {}))
                if t in unit_types:
                    a["keep_hierarchy"] = "1"
                if t in mods:
                    return {"attributes": {**a, **({"keep": "1"} if cut.keeps(mods, t, kept) else {})}, "ports": m["ports"], "cells": {}, "netnames": {}}
                more = {cn: {**m["cells"][cn], "attributes": {**m["cells"][cn].get("attributes", {}), "keep": "1"}} for q, cn in unread if q == t}
                return {**m, "attributes": a, "cells": {**m["cells"], **more}}
            E.auto = rtlil.dump({"modules": {t: module(t) for t in H if t in need}}, kj, first=E.auto)
            open(ys, "w").write(f"read_rtlil {kj}\nhierarchy -top {self.design}\nflatten\nopt_clean\nwrite_json {fj}\n"
                                f"select {self.design}\nwrite_json -selected {tj}\n")
            sh(["yosys", "-q", "-s", ys])
            self.flatkey, F = key, rtlil.load(fj)
            F["modules"].update(mods)
            for t in unit_types & F["modules"].keys() - mods.keys():
                flat[t] = on(t), F["modules"][t], loose_outputs(F["modules"], [t]), {}, {}
        here = {t: flat[t] for t in unit_types & F["modules"].keys()}
        self.known = {t: x[3 + self.exact_resets] for t, x in here.items()}
        return F, E.loose + sum(x[2] for x in here.values()) + loose_outputs(F["modules"], [self.design])

    def _tag_inst(self, spec, expand=None, dup=()):
        """Instance flow: the partition names module instances (path -> partition).
        Every other instance that is not an ancestor of a named one is a unit too, placed
        with its neighbours; only the logic of ancestors is flattened (glue).
        expand: further instances to flatten {path: partition} (their child instances
        become units of that partition; their own logic is glue placed there)."""
        design = self.design
        H = self._elaborate().mods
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
            units, glue, opened = {}, set(), collections.defaultdict(dict)

            def walk(m, prefix, inh):
                for cn, c in H[m]["cells"].items():
                    if c["type"] not in H:
                        continue
                    P = prefix + cn
                    seen.add(P)
                    q = spec.get(P, inh)
                    if P in anc or c["type"] in forced:
                        glue.add(c["type"])
                        opened[prefix][cn] = c["type"]
                        walk(c["type"], P + ".", q)
                    else:
                        units[P] = (c["type"], q)
            walk(design, "", None)
            bad = {t for t, _ in units.values()} & glue
            if not bad or self.whole:
                break
            forced |= bad
        missing = [P for P in spec if P not in seen]
        if missing:
            sys.exit(f"partition names unknown instance(s): {', '.join(missing[:5])}")
        if forced:
            self.notes.append(f"module(s) {', '.join(sorted(forced)[:4])} are both expanded and units: "
                              "flattened everywhere")
        self._contents(H, {design} | glue)
        H = None                                 # (the memory)
        H = self._elaborate().mods
        if bad:
            H = self._apart(H, opened, bad)
        return self._place(H, units, {}, None, glue_hint=expand, dup=dup)

    def _apart(self, H, opened, bad):
        """The modules H of the design if instances of the modules `bad` are opened in one place and units in another. The opened ones get
        modules of their own, and so does whatever contains them ({path of an opened instance, with a dot: {cell: module of an opened one}})."""
        H = dict(H)

        def module(t, prefix):
            new = {cn: x for cn, u in opened.get(prefix, {}).items() for x in [module(u, f"{prefix}{cn}.")] if x != u}
            if not new and t not in bad:
                return t
            # (the same name if the same is opened in it)
            x = f"{t}$open{hashlib.sha1(json.dumps(sorted(new.items())).encode()).hexdigest()[:8]}" if prefix else t
            H[x] = {**H[t], "cells": {cn: {**c, "type": new[cn]} if cn in new else c for cn, c in H[t]["cells"].items()}}
            return x
        module(self.design, "")
        return H

    def _contents(self, H, types):
        """Of the modules that a split takes apart (types), it has the netlist, and in that what their memories had read from files when the
        design was elaborated. These files are self.built_in: if one of them changes, the design has to be elaborated again. A unit reads
        its files when a run starts."""
        files, reads = set(), vr.reads(self.design)[0]
        for m, x in {(H[t].get("attributes", {}).get("hdlname", t), t) for t in types}:
            for arg in reads.get(m, ()):
                f = arg.strip('"') if arg[0] == '"' else H[x].get("parameter_default_values", {}).get(arg)
                if f is None:
                    self.notes.append(f"a memory in {m} has the contents of a file built in, {arg}: which one is not known here, so after a "
                                      f"change of it, remove {os.path.join(BUILD, self.design, 'hier.json')}")
                elif os.path.isfile(os.path.join(ROOT, f)):
                    files.add(os.path.join(ROOT, f))
        self.built_in = sorted(files)

    def _tag_rtl(self, part):
        """RTL mode: snap the partition to module instances. The coarsest instances whose
        cells all lie in one partition become units, compiled from the original Verilog;
        only the logic above them (glue) is flattened into the partition modules."""
        design = self.design
        H = self._elaborate().mods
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
        return self._place(H, units, name2part, glue_part)

    def _place(self, H, units, name2part, glue_part, glue_hint=None, dup=()):
        """Flatten everything but the units, place the glue cells, tag them for cut().
        units: path -> (module, partition or None: placed with its neighbours).
        glue_hint: instance path -> partition for the logic flattened from it."""
        design = self.design
        # (what the last round knew about its netlist goes first: large designs need the memory)
        self.post = self._memo = self._minfo = self._amemo = self._nmemo = self._ckmemo = self._lmemo = self._cdmemo = self._cklmemo = None
        unit_types = {t for t, _ in units.values()}

        def instance(m, P):
            "The module that an instance of the design is a cell of, and the name of that cell."
            for cn, c in H[m]["cells"].items():
                x = (m, cn) if cn == P else instance(c["type"], P[len(cn) + 1:]) if P.startswith(cn + ".") and c["type"] in H else None
                if x:
                    return x
        unread = getattr(self, "unread", set()) & set(units)
        while True:
            F = top = None
            F, n = self._flatten(H, unit_types, {instance(design, P) for P in unread})
            top = F["modules"][design]
            missing = {P for P in units if P not in top["cells"]}
            if missing <= unread:
                break
            unread |= missing      # (a wrapper that ignores an input: Yosys drops the units that only it was connected to)
        if missing:
            sys.exit(f"internal error: unit instance(s) lost in flattening: {', '.join(sorted(missing)[:3])}")
        self.unread = unread
        start_values(top)
        direct_outputs(top)
        if n:
            self.notes.append(f"{n} output bit(s) have a constant as a second driver: their readers get the constant")
        nbyp = bypass_feedthroughs(H, top, units)
        if nbyp:
            self.notes.append(f"bypassed {nbyp} feedthrough bit(s) of unit instances (clock/reset distribution)")
        memo = {}
        for c in top["cells"].values():          # (a core gets the whole bus and reads its own part)
            for pn, ix in cut.unread(F["modules"], c["type"], memo).items() if c["type"] in F["modules"] else ():
                c["connections"][pn] = ["x" if i in ix else x for i, x in enumerate(c["connections"].get(pn, []))]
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
        glue_spec = getattr(self, "glue_spec", {})
        # partitions that are played hold what the spec says, and nothing else (else they would need what the recording does not have)
        played = {int(q): int(x) for q, x in self.play["parts"].items()} if self.play else {}
        home = collections.defaultdict(set)      # instances whose flip-flops lie in several partitions have none themselves
        self.glue_name, placed = net_names(top, units), {}
        for k, q in glue_spec.items():
            if k.startswith("@"):
                home[k[1:]].add(q)
        for cn, c in top["cells"].items() if glue_spec else ():
            if cn not in units and c["type"] in SEQ_TYPES:   # (by the name of its net, with the bit if several share the net, or its own)
                net, i = self.glue_name.get(cn, ("", 0))
                k = next((k for k in (f"{net}[{i}]", net, cn, cn.replace("$flatten", "").replace("\\", ""), "@" + cell_path(cn)) if k in glue_spec), None)
                if k is not None:
                    placed[cn] = k
                    home[cell_path(cn)].add(glue_spec[k])
        lost = [k for k in glue_spec if not k.startswith("@")]
        lost = set(lost) - set(placed.values()) if lost else ()
        if lost:
            self.notes.append(f"{len(lost)} name(s) under \"glue\" in the spec fit no flip-flop of this netlist ({', '.join(sorted(lost)[:3])}): made from other "
                              "sources or with another version of Yosys? The split is exact all the same, but not the one that was meant")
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
            if cn in placed:
                assign[cn] = glue_spec[placed[cn]]
                continue
            votes = collections.Counter(name2part[bitname[x]] for x in obits[cn]
                                        if x in bitname and bitname[x] in name2part)
            if votes:
                assign[cn] = votes.most_common(1)[0][0]
            elif glue_hint:
                q = cell_path(cn)
                while q not in glue_hint and q:
                    q = q.rpartition(".")[0]
                if q in glue_hint and len(home.get(q, ())) < 2:
                    assign[cn] = glue_hint[q]
        if glue_part is None:
            # instance flow: state cells go to a partition that they exchange many bits with, and every
            # other unplaced cell joins its nearest placed neighbour
            # (breadth first from the named units, through glue and unnamed units)
            settle(top["cells"], units, assign, drv_of, ibits, played, [cn for cn in units if cn not in assign] if self.records else ())
            frontier = collections.deque(cn for cn, q in assign.items() if q not in played)
            while frontier:
                cn = frontier.popleft()
                for x in obits[cn] + ibits[cn]:
                    for nb in ([drv_of[x]] if x in drv_of else []) + rd_of.get(x, []):
                        if nb not in assign:
                            assign[nb] = assign[cn]
                            frontier.append(nb)
            if not assign:
                sys.exit("partition names no instance")
            first = collections.Counter(q for q in assign.values() if q not in played).most_common(1)[0][0]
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
                for q in played:
                    votes.pop(q, None)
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
                                            if isinstance(x, int) for r in rd_of.get(x, []) if r in assign and assign[r] not in played)
                if votes and cn not in placed:
                    assign[cn] = votes.most_common(1)[0][0]
        seq = {cn: assign[cn] for cn, c in top["cells"].items() if cn not in units and c["type"] in SEQ_TYPES}
        # logic that a primary output follows goes with most of the state that it reads (replicate() leaves it in place). If a die is taken
        # apart it stays with the die that it was in in the recording: that one has all that it reads
        rec = boundary.Recording(self.play["from"]) if played else None
        pos = {x: None for q in top["ports"].values() if q["direction"] == "output" for x in q["bits"] if isinstance(x, int)}
        if played:
            back, here = {p: q for q, p in rec.parts.items()}, {x: q for q, x in played.items()}       # (here: dies -> the partitions that play them)
            pos.update((x, back.get(p)) for x, p in zip((x for pn, _ in vr.ports(design)[1] for x in top["ports"][pn]["bits"]), rec.po) if x in pos)
        # (and so does logic of this die that something outside of it reads: what the die puts out)
        mine = {cn for cn in top["cells"] if rec.inside(f"{cell_path(cn)}.")} if played else set()
        inner = {cn for cn in mine if cn not in units}
        for x in [x for cn in inner if cn not in seq for x in obits[cn] if any(r not in mine for r in rd_of.get(x, ()))]:
            pos.setdefault(x, None)
        some = min((q for q in assign.values() if q not in played), default=None)
        for cn in top["cells"]:
            if cn in units or cn in seq or pos.keys().isdisjoint(obits[cn]):
                continue
            die = collections.Counter(q for q in map(pos.get, obits[cn]) if q is not None).most_common(1)
            if die and die[0][0] in here:
                assign[cn] = here[die[0][0]]
                continue
            votes, seen, todo = collections.Counter(), {cn}, [cn]
            while todo:
                for x in ibits[todo.pop()]:
                    d = drv_of.get(x)
                    if x in seen or d is None:
                        continue
                    seen.add(x)
                    if d in units or d in seq:
                        votes[assign[d]] += 1
                    elif d not in seen:
                        seen.add(d)
                        todo.append(d)
            if die or cn in inner:
                votes = {q: n for q, n in votes.items() if q not in played} or {some if assign[cn] in played else assign[cn]: 1}
            if votes:
                assign[cn] = min(votes, key=lambda q: (-votes[q], q))
        if self.replicate:
            # (a clock maker of this die that is copied into its partitions: the others get what it puts out, unless they had a copy of it in the recording)
            inner |= {cn for cn in dup if cn in units and assign[cn] not in played and cn not in rec.dup} if played else set()
            nrep = replicate(F, design, assign, set(units), set(dup), inner, played)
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
        self.unit_of = {q: rr[i] for q, i in renum.items() if i in rr}        # partition of the spec -> of this build
        self.unit_assign = {cn: assign[cn] for cn in units if cn in assign}   # partition numbering of the spec
        self.glue_seq = {cn: rr[renum[q]] for cn, q in seq.items() if q in renum}   # flip-flops, memories of the glue
        self.H = H
        return F, clock_bits(F, design), getattr(self, "bitsplit", None)

    def _bit_splits(self):
        """Boundary output ports whose bits have different support (a TL-UL device's
        response struct: a_ready follows the request combinationally, the response data
        comes from flops): {"cell|port": [[connection index, ...], ...]} for cut.cut,
        grouping the driver's bits by their support, so that each group gets a phase of
        its own instead of the whole port taking the largest one."""
        def canon(k):
            # (str() of a frozenset follows the hash seed: each run numbered the ports differently)
            if isinstance(k, tuple) and isinstance(k[-1], frozenset):
                return str((k[0], sorted(map(str, k[1]))))
            return str(k)
        lab = collections.defaultdict(dict)       # driver key -> connection index -> label
        after, keyof = {}, {}

        def phase(a, P):
            "The phase after those of the boundary ports that partition a's input P comes from (None: there are none)."
            if (a, P) not in after:
                after[(a, P)] = max(((x[0], x[1] + 1) for q in self._insrc(a, P) for x in [self.port_phase.get(q, (0, 0))]), default=None)
            return after[(a, P)]
        for (a, pn), sup in sorted(self.support.items()):
            if not any(it[0] in ("bnd", "ckbnd") for it in sup):
                continue
            mod = self.mods[a]
            M, drv, inbit = self._modinfo(mod)
            bits = M["ports"][pn]["bits"]
            if len(bits) < 2:
                continue
            sig = []
            for x in bits:
                if not isinstance(x, int) or x not in drv:
                    continue
                # key: the phase the bit would have on its own (from the phases of the
                # boundary inputs it follows combinationally), and its other support
                s = self._netsup(mod, x, 1)       # (many bits share one)
                if (a, id(s)) not in keyof:
                    ph, other = None, set()
                    for it in s:
                        if it[0] == "rst":
                            continue
                        q = phase(a, it[1]) if it[0] == "in" else None
                        if q:
                            ph = max(ph or q, q)
                        else:
                            other.add((it[0], pname(it[1])) + tuple(it[2:]))
                    keyof[(a, id(s))] = (ph, frozenset(other)), s
                cn, opn = drv[x]
                v = M["cells"][cn]["connections"][opn]
                sig.append((keyof[(a, id(s))][0], f"{cn}|{opn}", v.index(x)))
            keys = {k for k, _, _ in sig}
            if len(keys) > 8:      # too fine: by phase alone
                sig = [(k[0], d, i) for k, d, i in sig]
                keys = {k for k, _, _ in sig}
            if len(keys) > 8:
                sig = [(bool(k), d, i) for k, d, i in sig]
                keys = {k for k, _, _ in sig}
            if len(keys) < 2:
                continue
            order = {k: j for j, k in enumerate(sorted(keys, key=canon))}
            for k, d, i in sig:
                lab[d][i] = (pn, order[k])
        out = {}
        for d, m in lab.items():
            g = collections.defaultdict(list)
            for i, l in sorted(m.items()):
                g[l].append(i)
            if len(g) > 1:
                out[d] = [g[l] for l in sorted(g)]
        return out

    def _insrc(self, a, P):
        """Boundary sources (partition, output port) of partition a's input P ("port" or
        "port#i")."""
        P, i = (P.rsplit("#", 1)[0], int(P.rsplit("#", 1)[1])) if "#" in P else (P, None)
        return sorted({r[4] for r in self.pin[a] if r[0] == "bnd" and r[1] == P
                       and (i is None or r[2] <= i < r[2] + r[3])})

    @staticmethod
    def _merge_splits(a, b):
        """Common refinement of two bit splits (see _bit_splits)."""
        out = {}
        for d in set(a) | set(b):
            la = {i: j for j, ix in enumerate(a.get(d, [])) for i in ix}
            lb = {i: j for j, ix in enumerate(b.get(d, [])) for i in ix}
            g = collections.defaultdict(list)
            for i in sorted(set(la) | set(lb)):
                g[(la.get(i, -1), lb.get(i, -1))].append(i)
            out[d] = [g[l] for l in sorted(g)]
        return out

    def _seqfree(self, m):
        "Module m (and everything under it) has no flops or memories (latches are allowed)."
        M = self.post["modules"][m]
        return all(c["type"] not in self.EDGE and c["type"] not in self.ASYNC and c["type"] != "$mem_v2" and
                   (c["type"] not in self.post["modules"] or self._seqfree(c["type"])) for c in M["cells"].values())

    def _mixed_units(self):
        """Unit instances that drive a clock input of another partition which changes at
        several levels of a time step: (flop-free ones, to duplicate into the users'
        partitions; ones with child instances, or that switch between a clock they get and
        one they make, to expand so that the clock logic inside them, a gate, a mux or a
        divider flop, becomes a unit of its own or glue, which replicate() copies)."""
        dup, exp = set(), {}
        for a, pn, b in getattr(self, "mixedck", []) + getattr(self, "localck", []):
            M, drv, inbit = self._modinfo(self.mods[a])
            for x in M["ports"][pn]["bits"]:
                if isinstance(x, int) and x in drv:
                    cn = drv[x][0]
                    t = M["cells"][cn]["type"]
                    if t not in self.post["modules"] or cn not in self.units:
                        continue
                    if self._seqfree(t):
                        dup.add(cn)
                    elif cn in self.unit_assign and (
                            any(c["type"] in self.H for c in self.H[self.units[cn][0]]["cells"].values()) or
                            len({it[0] for it in self._instsup(t, M["cells"][cn]["connections"], drv[x][1], x, 2)} & {"in", "clk"}) == 2):
                        exp[cn] = self.unit_assign[cn]
                    else:
                        # a leaf: duplicated whole, flops and all (a divider's flop on a
                        # muxed clock); every copy sees the same inputs and holds the same state
                        dup.add(cn)
        return dup, exp

    def _netdesc(self, a, pn):
        """Names and drivers of the bits of partition a's port pn (diagnostics)."""
        M, drv, inbit = self._modinfo(self.mods[a])
        names = collections.defaultdict(list)
        for nn, q in M["netnames"].items():
            for x in q["bits"]:
                if isinstance(x, int):
                    names[x].append(nn)
        out = []
        for x in M["ports"][pn]["bits"][:2]:
            nm = sorted((n for n in names.get(x, []) if not n.startswith("$")), key=len)[:3]
            d = drv.get(x)
            dd = f"{d[0]} ({M['cells'][d[0]]['type'][:60]})" if d else "-"
            out.append(f"bit {x}: names {nm}, driver {dd}")
        return "; ".join(out)

    def _unsupported(self, text, *groups):
        spec = {p: q for q, p in getattr(self, "unit_of", {}).items()}
        return Unsupported(text, [sorted({spec.get(p, p) for p in g}) for g in groups])

    def _check_mixed(self):
        if getattr(self, "mixedck", None):
            a, pn, b = self.mixedck[0]
            raise self._unsupported(
                f"partition {b}: clock input p{a}.{pn} changes at several levels of a time step (e.g. a "
                f"clock mux or gate whose control changes with the clock); place that clock logic with its users"
                f"\n  phase {self.port_phase.get((a, pn))}, lmin {self.port_lmin.get((a, pn))}; {self._netdesc(a, pn)}",
                *((x, y) for x, _, y in self.mixedck))

    def conflicts(self):
        """What the runtime cannot do in this split: a list of Unsupported."""
        out = [self._unsupported(f"partition {p}: a latch is closed by partition {q} in the same moment as its data changes; not "
                                 "supported between partitions", [p, q]) for p, q in self.latchtie]
        out += [self._unsupported(f"partition {p}: a latch is closed by {pn}, a clock that it loops back, in the same moment as its data changes", [p])
                for p, pn in sorted(self.looptie)]
        out += [self._unsupported(f"partition {p}: flip-flops take a value from partition {q} at the clock edge at which it follows the level of "
                                  "that clock (an open latch, say); not supported between partitions", ps) for p, q, ps in self._level_ties()]
        out += [self._unsupported(f"partition {p}: registers on a clock that data inputs change ({', '.join(x)}) need a value from partition {q} of the "
                                  "same moment; not supported between partitions", [p, q]) for p, q, x in self._pin_ties()]
        out += [self._unsupported(f"partition {n[0]}: {n[1]} changes at several levels of a time step, with a clock that is not looped back, and partition "
                                  f"{b} needs a value from in between", [n[0], b]) for n, rs in self.nover for b in sorted(rs)]
        for p in range(self.k):
            try:
                self._schedule(p)
            except Unsupported as e:
                out.append(e)
        return out

    def _cascade_units(self):
        """Unit instances that clock some of their own logic with clocks derived inside
        them (a clock manager's reset synchronizers on its divided clocks):
        {path: partition (spec numbering)}."""
        out = {}
        for P, (t, q) in self.units.items():
            if P not in self.unit_assign or t not in self.post["modules"]:
                continue
            if any(hi >= 2 for lo, hi in self._ckports(t).values()):
                out[P] = self.unit_assign[P]
        return out

    def _loopback(self):
        """Cut clocks a partition derives from its own flops (a divider and the logic on
        its output in one partition). Verilator runs such logic in the same eval() as the
        flops that make its clock, one iteration later, so it would sample the boundary
        inputs as they were before the time step, where the monolithic model's flops see
        the values other partitions' flops produced earlier in the step. The cut is made at
        the flop (the root of the derived clock): everything on a combinational path from
        it to a clock pin (gates, muxes, the clock pins themselves) reads a new input port
        instead, fed from a new output port through a channel from the partition to itself,
        so it updates in a later eval, at the phase after the clock changes, with every
        earlier input of the step applied (see _channels)."""
        post = self.post
        top = post["modules"][self.design]
        self.loopkey = {}
        nb = 1 + max([x for m in post["modules"].values() for v in m["netnames"].values()
                      for x in v["bits"] if isinstance(x, int)] + [1])
        total = 0
        for pc in top["cells"].values():
            mn = pc["type"]
            if mn not in post["modules"] or not re.search(r"_p\d+$", mn):
                continue
            M, drv, inbit = self._modinfo(mn)
            work = []
            for cn, c in M["cells"].items():
                t, con = c["type"], c["connections"]
                if t in self.EDGE or t in self.ASYNC:
                    pins = ["CLK"]
                elif t == "$mem_v2":
                    pins = ["WR_CLK", "RD_CLK"]
                elif t in post["modules"]:
                    pins = list(self._ckbits(t))         # (a bus can hold clocks and other signals)
                else:
                    continue
                for pin in pins:
                    P, at = pname(pin), int(pin.rsplit("#", 1)[1]) if "#" in pin else 0
                    for i, x in enumerate(pbits(con, pin), at):
                        if isinstance(x, int):
                            work.append((x, (cn, P, i)))
            # nets in the combinational fan-in of the partition's outputs: a derived clock
            # the partition exports is cut where it leaves for its local users, so that
            # the exported copy changes at its own level
            fanin = set()
            stk = [x for pn, q in M["ports"].items() if q["direction"] == "output"
                   for x in q["bits"] if isinstance(x, int)]
            while stk:
                x = stk.pop()
                if x in fanin:
                    continue
                fanin.add(x)
                if x not in drv:
                    continue
                cn, opn = drv[x]
                c = M["cells"][cn]
                t, con = c["type"], c["connections"]
                if t in post["modules"]:
                    stk += [y for it in self._modsup(t, opn) if it[0] == "in"
                            for y in con.get(it[1], []) if isinstance(y, int)]
                elif not (t in self.EDGE or t in self.ASYNC or t == "$mem_v2"):
                    stk += [y for pn, d in c.get("port_directions", {}).items() if d == "input"
                            for y in con[pn] if isinstance(y, int)]

            def onelevel(x):
                sup = self._netsup(mn, self._galias(mn, x)[0], 2)
                lv = {it[3] - 1 for it in sup if it[0] == "clk"} | \
                    {-1 for it in sup if it[0] == "in" and self._is_clockish(mn, pname(it[1]), reset=False)}
                return len(lv) == 1 and all(self._is_clockish(mn, pname(it[1])) for it in sup if it[0] == "in") and \
                    min(lv) >= 0       # (level -1: follows the primary clocks, nothing to cut)
            # backwards along clock paths to the flops that make derived clocks
            roots = collections.defaultdict(set)
            seen = set()
            while work:
                x, edge = work.pop()
                if (x, edge) in seen:
                    continue
                seen.add((x, edge))
                if x in inbit or x not in drv:
                    continue
                if onelevel(x):
                    # the nearest net that changes at one level: logic before it (a clock
                    # gate's latch, say) keeps evaluating with the flops that make it
                    roots[x].add(edge)
                    continue
                cn, opn = drv[x]
                c = M["cells"][cn]
                t, con = c["type"], c["connections"]
                if t in self.EDGE or t in self.ASYNC or t == "$mem_v2":
                    roots[x].add(edge)
                    continue
                if t in post["modules"]:
                    sup = self._instsup(t, con, opn, x, 2)
                    lv = {it[3] for it in sup if it[0] == "clk"}
                    if len(lv) == 1:
                        roots[x].add(edge)          # a flop inside the unit (its "in"
                        continue                    # items: asynchronous resets)
                    for it in sup:
                        if it[0] == "in":
                            P = pname(it[1])
                            idx = [int(it[1].rsplit("#", 1)[1])] if "#" in it[1] else range(len(con.get(P, [])))
                            for i in idx:
                                y = con.get(P, [])[i]
                                if isinstance(y, int):
                                    work.append((y, (cn, P, i)))
                    continue
                for pn, d in c.get("port_directions", {}).items():     # combinational, latch
                    if d == "input":
                        for i, y in enumerate(con[pn]):
                            if isinstance(y, int):
                                work.append((y, (cn, pn, i)))
            skip = getattr(self, "noloop", set())
            for x in sorted(roots):
                key = f"{mn}|{min(roots[x])}"
                if key in skip:
                    continue                # not needed (see _loops_unneeded)
                k = sum(1 for q in M["ports"] if q.startswith("$lpi"))
                self.loopkey[(mn, f"$lpi{k}")] = key
                xi, tb = nb, nb + 1
                nb += 2
                M["ports"][f"$lpi{k}"] = {"direction": "input", "bits": [xi]}
                M["ports"][f"$lpo{k}"] = {"direction": "output", "bits": [x]}
                M["netnames"][f"$lpi{k}"] = {"bits": [xi], "hide_name": 0, "attributes": {}}
                for cn, pin, i in roots[x]:
                    M["cells"][cn]["connections"][pin][i] = xi
                pc["connections"][f"$lpi{k}"] = [tb]
                pc["connections"][f"$lpo{k}"] = [tb]
                top["netnames"][f"$lp${mn}${k}"] = {"bits": [tb], "hide_name": 1, "attributes": {}}
                total += 1
        if total:
            self.notes.append(f"looped back {total} clock(s) derived inside their partition")
            self._minfo, self._memo, self._amemo, self._nmemo, self._ckmemo, self._lmemo = {}, {}, {}, {}, {}, {}
            self._cdmemo = {}

    def _loops(self):
        """What the logic behind every looped-back clock has to do with the rest of its partition: {partition: {key, see _loopback:
        Loop}}, with the clocks that come from other partitions as "MODULE|ckin:PORT"."""
        res = {}
        for p, mn in self.mods.items():
            M, drv, inbit = self._modinfo(mn)
            L = res[p] = {}
            rd = collections.defaultdict(list)        # net -> (cell, input port)
            for cn, c in M["cells"].items():
                t = c["type"]
                dirs = ({q: v["direction"] for q, v in self.post["modules"][t]["ports"].items()}
                        if t in self.post["modules"] else c.get("port_directions", {}))
                for pn, d in dirs.items():
                    if d != "output":
                        for x in c["connections"].get(pn, []):
                            if isinstance(x, int):
                                rd[x].append((cn, pn))

            def fwd(bits):
                """Forward along a clock path to what it clocks: (cells and units it
                clocks, per unit the clock ports reached, nets on the path)."""
                clocked, seen, stk = [], set(), [x for x in bits if isinstance(x, int)]
                ckin = collections.defaultdict(set)
                while stk:
                    x = stk.pop()
                    if x in seen:
                        continue
                    seen.add(x)
                    for cn, pn in rd.get(x, []):
                        c = M["cells"][cn]
                        t = c["type"]
                        if t in self.post["modules"]:
                            # a unit: clocked if the port clocks something in it; and the
                            # clock passes on through its outputs that follow the port (a
                            # clock mux, a clock gate)
                            if pn in self._ckports(t):
                                clocked.append(cn)
                                ckin[cn].add(pn)
                            for op, v in self.post["modules"][t]["ports"].items():
                                if v["direction"] == "output" and any(
                                        it[0] in ("in", "clk") and pname(it[1]) == pn for it in self._modsup(t, op)):
                                    stk += [y for y in c["connections"].get(op, []) if isinstance(y, int)]
                        elif t in SEQ_TYPES:
                            clocked.append(cn)
                        else:
                            stk += [y for op, d in c.get("port_directions", {}).items() if d == "output"
                                    for y in c["connections"][op] if isinstance(y, int)]
                return clocked, ckin, seen
            regshut = self._regshut(mn)
            for lpi, q in M["ports"].items():
                key, ph = self.loopkey.get((mn, lpi)), self.port_phase.get((p, "$lpo" + lpi[4:]))
                if key is None or ph is None:
                    continue
                # forward along the clock path to what it clocks, and from there back to the input ports it takes values from
                clocked, ckin, seen = fwd(q["bits"])
                reads = set()
                for cn in dict.fromkeys(clocked):
                    c = M["cells"][cn]
                    t, con = c["type"], c["connections"]
                    if t in self.post["modules"]:
                        # only the ports sampled on the clock ports the looped-back clock
                        # reaches (a unit with several clocks: alert_handler's EDN side)
                        ck, cd = self._ckports(t), self._ckdata(t)
                        dpins = set()
                        for pn in ckin.get(cn, ()):
                            w = len(self.post["modules"][t]["ports"][pn]["bits"])
                            for i, y in enumerate(con.get(pn, [])):
                                if y in seen:
                                    dpins |= cd.get(pn if w == 1 else f"{pn}#{i}", set())
                        dpins = [pn for pn in dpins if pn not in ck]
                    else:
                        skipp = {"CLK", "WR_CLK", "RD_CLK", "EN" if t in ("$dlatch", "$adlatch") else ""} | \
                            (set() if self.exact_resets else set(self.ASYNC.get(t, [])))
                        dpins = [pn for pn, d in c.get("port_directions", {}).items()
                                 if d == "input" and pn not in skipp]
                    reads |= {pname(it[1]) for pn in dpins for y in con.get(pn, []) if isinstance(y, int)
                              for it in self._netsup(mn, y, 0) if it[0] == "in"}
                shut = set()
                for cks, D in regshut:                   # (the latches that its registers close sample their data as well)
                    if lpi in cks:
                        shut |= {pname(it[1]) for it in D if it[0] == "clk"}
                        reads |= {pname(it[1]) for it in D if it[0] == "in"}
                L[key] = Loop(ph[0], set(clocked), lpi, reads, shut)
                L[key].made, L[key].resets = self._makers(mn, M["ports"]["$lpo" + lpi[4:]]["bits"])
            # logic on derived clocks from other partitions also updates in a later eval, at its clock's phase
            ckp = self._ckports(mn)
            for P, q in M["ports"].items():
                if q["direction"] != "input" or P.startswith("$lpi") or P not in ckp:
                    continue
                if not any(r[0] == "bnd" and r[1] == P for r in self.pin[p]):
                    continue
                lv = max((self.port_phase.get(sq, (0, 0))[0] for sq in self._insrc(p, P)), default=-1)
                if lv < 0:
                    continue
                L[f"{mn}|ckin:{P}"] = Loop(lv, set(fwd(q["bits"])[0]), P, set(),
                                           {pname(it[1]) for cks, D in regshut if P in cks for it in D if it[0] == "clk"})
            for x in L.values():
                x.src = self._seqsrc(mn, x.cells)
                x.loops = {self.loopkey[(mn, P)] for P in x.reads if (mn, P) in self.loopkey}
        return res

    def _early_reads(self, p, x, lv):
        """The boundary inputs that logic behind looped-back clock x (a Loop) of partition p takes values from and that can change in a
        time step before it updates, if that is one level after lv (and perhaps once more later: a register whose reset comes from a
        derived clock). (Primary inputs and the reset change after the eval of a falling edge.)"""
        return {P for P in x.reads if (self.mods[p], P) not in self.loopkey and any(self.port_lmin.get(sq, 0) < lv + 1 for sq in self._insrc(p, P))}

    @staticmethod
    def _tied(x, lx, y):
        """Logic in one partition on two derived clocks, x not looped back (at level lx) and y looped back, or from another partition:
        y's updates in a later eval. Why this is not exact, or None. It is if neither samples the other against the monolithic order (flops on a clock
        of level L see the new values of flops on clocks of lower levels and the old values of the rest)."""
        both = x.cells & y.cells
        if both:
            return f"both clock {sorted(both)[:2]}"
        if lx >= y.level and (y.src & x.cells or x.port in y.shut):
            return f"what it clocks (level {y.level}) samples {sorted(y.src & x.cells or {x.port})[:2]}"
        if y.level < lx and (x.src & y.cells or y.port in x.shut):
            return f"what this one clocks (level {lx}) samples {sorted(x.src & y.cells or {y.port})[:2]}"

    def _loops_unneeded(self):
        """Loopback cuts (keys, see _loopback) that change nothing: the logic clocked by
        the looped-back clock samples no boundary input that can change earlier in the
        time step than that logic updates (phase below its clock phase). Verilator then runs it in the same eval() as the flops that
        make its clock with the same values, and the partition saves an eval() per edge
        of the derived clock."""
        out, why = set(), {}
        for p, L in self._loops().items():
            for d, x in L.items():
                bad = self._early_reads(p, x, x.level)
                if bad:
                    why[d] = f"reads {sorted(bad)[:2]}"
                elif "|ckin:" not in d:
                    out.add(d)
            changed = True
            while changed:
                changed = False
                for d in sorted(out & set(L)):
                    # (a read of a kept loop's signal keeps the reader's loop)
                    kept = sorted(k for k in L[d].loops if k != d and k not in out)
                    w = f"its logic reads the looped-back signal of {kept[0]}" if kept else next(
                        (f"{k} is looped back: {t}" for k in L if k not in out for t in [self._tied(L[d], L[d].level, L[k])] if t), None)
                    if w:
                        out.discard(d)
                        why[d], changed = w, True
        if VERBOSE:
            for k, w in sorted(why.items())[:40]:
                log(f"  loopback kept: {k}: {w}")
            for k in sorted(out)[:40]:
                log(f"  loopback dropped: {k}")
        return out

    def _free_loops(self):
        """Some looped-back clocks have no level of their own: a divider behind a clock multiplexer whose select changes with the
        clock toggles at one of two levels, and a gate can depend on registers that it clocks itself. No fixed order of evals
        is right for what they clock. Others close a latch in the moment in which its data changes; through a channel they would come
        too late for that. Such a clock is not looped back (result: whether there are more of these now), so that Verilator
        runs its logic in the eval in which it changes, as often as it takes, like the monolithic model does. That
        is exact if neither this logic nor what exchanges values with it takes values from other partitions that may have changed
        before in the same time step; otherwise the partitions which these come from have to be one with this one. The clocks of
        the registers that make such a clock are not looped back either: it would change with them, in a later eval than the
        others of these clocks."""
        cyclic = {n for c in self.cycles if all(x[0] == c[0][0] and x[1].startswith("$lpo") for x in c) for n in c}
        nodes = cyclic | {(a, pn) for a, pn, b in self.mixedck if a == b and pn.startswith("$lpo")} | self.looptie
        for p in self.mods if self.loopkey and not self.cycles else ():
            try:
                self._schedule(p)
            except Unsupported as e:
                nodes |= e.loops
        level = {self.loopkey[(self.mods[a], "$lpi" + pn[4:])]: math.inf if (a, pn) in cyclic else self.port_phase[(a, pn)][0] for a, pn in nodes}
        if not level:
            return False
        loops = self._loops()
        for p, L in loops.items():
            work = [d for d in level if d in L]
            while work:
                d = work.pop()
                x, bad, why = L[d], set(), "what it clocks takes values that another partition can change in the same time step before"
                bad |= {n[0] for P in self._early_reads(p, x, level[d]) for n in self._insrc(p, P)}
                other = {n[0] for X in ((x.made, x.resets) if self.exact_resets else (x.made,)) for P in X[1] for n in self._insrc(p, P)} - {p}
                if other:
                    bad, why = bad | other, "it follows values of another partition"
                for k, y in L.items():
                    made = [y.cells & X[0] or y.port in X[1] for X in (x.made, x.resets)]
                    if k not in level and (made[0] or made[1] and ("|ckin:" not in k or self.exact_resets) or
                                           k in x.loops or d in y.loops or self._tied(x, level[d], y)):
                        if "|ckin:" in k:
                            bad |= {n[0] for n in self._insrc(p, y.port)}
                            why = "what it clocks exchanges values with logic on a derived clock from another partition, or such logic makes it"
                        else:
                            level[k] = y.level
                            work.append(k)
                if bad:
                    raise self._unsupported(f"partition {p}: a clock that changes at several levels of a time step (a clock multiplexer or gate whose control "
                                            "changes with the clock, or what is derived from its output) or that closes a latch in the moment in which its data "
                                            f"changes; and {why}", sorted({p} | bad))
        self.noloop |= set(level)
        self.cyclic |= {a for a, _ in cyclic}
        return True

    def _ck_need(self, p, cks):
        """Input channels of partition p that the logic clocked by input channels cks
        (clock inputs and loopbacks evaluated at one phase) can sample (see _sampled), plus the
        clock channels themselves. An eval at that phase needs only these applied; the
        others are applied before the next eval that needs them."""
        d2c, c2d = collections.defaultdict(set), collections.defaultdict(list)
        key = {}
        for ci, ch in enumerate(self.chans):
            if ch["dst"] == p:
                for pn in ch["ports"]:
                    key[(ch["src"], pn)] = ci
        for r in self.pin[p]:
            if r[0] in ("bnd", "early") and r[4] in key:
                d2c[r[1]].add(key[r[4]])     # (a bus can come from several partitions)
                c2d[key[r[4]]].append(r[1])
        return set(cks).union(*(d2c.get(P, ()) for P in self._sampled(p, {P for ci in cks for P in c2d[ci]})))

    def _sampled(self, p, cps):
        """Input ports of partition p that the logic clocked by its input ports cps can sample: those in the
        combinational fan-in of its flops' data, enable and asynchronous pins (per unit, the ports sampled on the
        clock ports the clocks reach, see _ckdata), and of the data of the latches that these flops close."""
        mn = self.mods[p]
        memo = ("sampled", mn, frozenset(cps))
        if memo in self._cdmemo:
            return self._cdmemo[memo]
        M = self.post["modules"][mn]
        if self._cdmemo.get(("readers",), [None])[0] != mn:       # (one partition is asked about after the other)
            self._cdmemo[("readers",)] = [None]
            rd = collections.defaultdict(list)
            for cn, c in M["cells"].items():
                t = c["type"]
                dirs = ({q: v["direction"] for q, v in self.post["modules"][t]["ports"].items()}
                        if t in self.post["modules"] else c.get("port_directions", {}))
                for pn, d in dirs.items():
                    if d != "output":
                        e = (cn, pn)
                        for x in c["connections"].get(pn, []):
                            if isinstance(x, int):
                                rd[x].append(e)
            self._cdmemo[("readers",)] = [mn, rd]
        rd = self._cdmemo[("readers",)][1]
        stk = [x for P in cps for x in M["ports"][P]["bits"] if isinstance(x, int)]
        seen, ckin, clocked = set(), collections.defaultdict(set), []
        while stk:                                   # forward along the clock paths
            x = stk.pop()
            if x in seen:
                continue
            seen.add(x)
            for cn, pn in rd.get(x, []):
                c = M["cells"][cn]
                t = c["type"]
                if t in self.post["modules"]:
                    if pn in self._ckports(t):
                        clocked.append(cn)
                        ckin[cn].add(pn)
                    stk += [y for op in self._outof(t, pn) for y in c["connections"].get(op, []) if isinstance(y, int)]
                elif t in SEQ_TYPES:
                    clocked.append(cn)
                else:
                    stk += [y for op, d in c.get("port_directions", {}).items() if d == "output"
                            for y in c["connections"][op] if isinstance(y, int)]
        data = {}
        for cn in dict.fromkeys(clocked):
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            if t in self.post["modules"]:
                cd, w = self._ckdata(t), self.post["modules"][t]["ports"]
                dp = set()
                for pn in ckin[cn]:
                    for i, y in enumerate(con.get(pn, [])):
                        if y in seen:
                            dp |= cd.get(pn if len(w[pn]["bits"]) == 1 else f"{pn}#{i}", set())
                bits = [y for q in dp for y in con.get(q, [])]
            else:
                sk = {"CLK", "WR_CLK", "RD_CLK"} | ({"EN"} if t in ("$dlatch", "$adlatch") else set())
                bits = [y for pn, d in c.get("port_directions", {}).items() if d == "input" and pn not in sk
                        for y in con.get(pn, [])]
            data.update(dict.fromkeys(bits))
        sup = {id(s): s for y in data if isinstance(y, int) for s in [self._netsup(mn, y, 0)]}       # (many nets share one)
        out = {pname(it[1]) for it in set().union(*sup.values()) if it[0] in ("in", "rst")}
        for cks, D in self._regshut(mn):
            if not cks.isdisjoint(cps):
                out |= {pname(it[1]) for it in D if it[0] in ("in", "rst")}
        self._cdmemo[memo] = out
        return out

    @of_ports
    def _outof(self, m, port):
        "Output ports of module m that change with its input port, at once or at its edges."
        return [op for op, v in self.post["modules"][m]["ports"].items() if v["direction"] == "output"
                and any(it[0] in ("in", "clk") and pname(it[1]) == port for it in self._modsup(m, op))]

    def _regshut(self, m):
        """The latches in module m and below that registers close (the enable of a clock gate behind a divider, say): [(input
        ports that clock these registers, support of the latches' data)]. Such a latch keeps what its data was just before the
        registers changed, so the data is sampled at the edges of that clock like that of the registers."""
        res = [({pname(it[1]) for it in E if it[0] == "clk" and it[3] > 0}, D) for E, D in self._latches(m).items()]
        return [(cks, D) for cks, D in res if cks]

    def _makers(self, mn, nets):
        """What nets of module mn follow through combinational logic and latches: (the registers, memories and units that they come
        from, the input ports of mn), and the same for what reaches them only through an asynchronous pin of such a register."""
        drv = self._modinfo(mn)[1]
        res, seen, stack = ((set(), set()), (set(), set())), set(), [(x, False) for x in nets if isinstance(x, int)]
        while stack:
            x, r = stack.pop()
            if (x, r) in seen or (x, False) in seen:
                continue
            seen.add((x, r))
            items, kids = self._edges(mn, x, False, 1)
            for it in items:
                if it[0] in ("in", "rst"):
                    res[r or it[0] == "rst"][1].add(pname(it[1]))
                else:
                    res[r][0].add(drv[x][0])
            stack += [(y, r or q) for y, q in kids]
        return res

    def _seqsrc(self, mn, cells):
        """Sequential cells and unit instances of module mn whose outputs reach the data
        inputs of `cells` (flops, memories, unit instances) through combinational logic, or reset registers that do."""
        M, nets = self._modinfo(mn)[0], []
        for cn in cells:
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            if t in self.post["modules"]:
                ck = self._ckports(t)
                nets += [x for pn, v in self.post["modules"][t]["ports"].items()
                         if v["direction"] == "input" and pn not in ck for x in con.get(pn, [])]
            else:
                sk = {"CLK", "WR_CLK", "RD_CLK"}
                nets += [x for pn, d in c.get("port_directions", {}).items() if d == "input" and pn not in sk
                         for x in con.get(pn, [])]
        (a, _), (b, _) = self._makers(mn, nets)
        return a | b

    def _is_clockish(self, m, port, reset=True):
        "Input port `port` of partition module m carries a primary clock or the reset."
        top = self.post["modules"][self.design]
        for pc in top["cells"].values():
            if pc["type"] == m:
                bits = pc["connections"].get(port, [])
                tp = {x: pn for pn, q in top["ports"].items() for x in q["bits"]}
                ok = set(self.clocks) | ({self.reset[0]} if self.reset and reset else set())
                return bool(bits) and all(tp.get(x) in ok for x in bits)
        return False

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
        for cn, c in top["cells"].items():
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
        if sorted(self.mods) != list(range(self.k)):
            sys.exit("internal error: an unexpected set of partitions")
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
                            if s[1] == p and pn.startswith("$lpi"):
                                key = ("bnd", (p, s[2]), s[3])      # a clock loopback
                                self.reads[(p, p)].add(s[2])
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
        self.latein, self._runs, self._cnmemo = {}, {}, ({}, {})             # see _late_inputs, _source, _canon
        self._pin_clocks()
        self._channels()

    def _channels(self):
        """Channels: per (sender, receiver, phase). Within a time step, events happen in
        Verilator's order: primary clocks change (level -1), flops on them update (level
        0), flops on clocks derived from those (dividers) update one iteration later
        (level 1), and so on; within a level, combinational logic settles. A boundary
        output's phase is (level, combinational depth): depth-0 outputs of level L come
        from flops updating at L; an output that depends combinationally on boundary
        inputs has 1 + the largest depth of those inputs (e.g. valid -> arbitration ->
        ready in a crossbar); an output clocked by a boundary input X (a derived clock
        from another partition) is at level(X) + 1 (more for clocks derived from X); an
        output that follows a primary clock combinationally (a gated clock) is at level
        -1. A partition handles a time step's phases in order; at phase P it has applied
        the step's messages of every input it needs whose phase is below P, so flops
        that update at level L sample exactly what Verilator's flops of level L sample.
        Runnable unless the dependencies (per port) form a cycle at one phase."""
        pdeps, base = {}, {}
        own, ckall = {}, {}
        for (a, b2), ports in self.reads.items():
            for pn in ports:
                if (a, pn) in pdeps:
                    continue
                comb, ck, items, lv = set(), {}, [], []
                for sitem in self.support[(a, pn)]:
                    k = sitem[0]
                    if k == "rstbnd":
                        continue             # a reset from another partition: no phase and no event (see _trace)
                    if k in ("bnd", "ckbnd"):
                        for r in self.pin[a]:
                            if r[0] == "bnd" and r[1] == sitem[1]:
                                if k == "bnd":
                                    comb.add(r[4])
                                else:
                                    ck[r[4]] = max(ck.get(r[4], 0), sitem[2])
                                    ckall.setdefault((a, pn), set()).add((r[4], sitem[2]))
                    elif k == "clk":
                        items.append((sitem[3] - 1, 0))
                        lv.append(sitem[3] - 1)
                    elif k in ("ckpi", "ckreset"):
                        # (a reset edge reaches derived clocks only at t = 0)
                        nm = sitem[1] if k == "ckpi" else self.reset[0]
                        items.append(((self.latein.get(nm, 0) if nm in self.pinall else 0) + sitem[-1] - 1, 0))
                    elif k == "clockdata":
                        items.append((-1, 0))
                        lv.append(-1)
                    else:       # primary input, (asynchronous) reset: sampled data, level 0
                        items.append((self.latein.get(sitem[1], 0) if k in ("pi", "rstdata") else 0, 0))
                pdeps[(a, pn)] = (comb, ck)
                base[(a, pn)] = (max(items), min(lv) if lv else None) if items else None
                own[(a, pn)] = lv
        self.port_deps, self.port_base = pdeps, base       # (used by tools/autosplit.py)
        phase, lmin, state, cyc = {}, {}, {}, []

        def dfs(node, stack):
            state[node] = 1
            comb, ck = pdeps.get(node, (set(), {}))
            b = base.get(node)
            ph, lm = (b[0], b[1]) if b else (None, None)
            for dep in sorted(comb | set(ck)):
                if state.get(dep) == 1:
                    cyc.append(stack[stack.index(dep):] + [dep] if dep in stack else [dep, node])
                    continue
                if dep not in state:
                    dfs(dep, stack + [dep])
                dp, dm = phase[dep], lmin[dep]
                for q, m2 in ([((dp[0], dp[1] + 1), dm)] if dep in comb else []) + \
                        ([((dp[0] + ck[dep], 0), dm + ck[dep])] if dep in ck else []):
                    ph = q if ph is None else max(ph, q)
                    lm = m2 if lm is None else min(lm, m2)
                    # (lm: the lowest level of the clocks and clock-derived values it follows)
            phase[node] = ph if ph is not None else (0, 0)
            lmin[node] = lm if lm is not None else phase[node][0]
            if lm is None:
                lmin[node] = phase[node][0]
            state[node] = 2
        for node in sorted(pdeps):
            if node not in state:
                dfs(node, [node])
        self.comb_through = [(c[0][0], c[0][1], ("bnd", " -> ".join(f"p{x[0]}.{x[1]}" for x in c)))
                             for c in cyc]
        self.comb_cycles, self.cycles = [sorted({x[0] for x in c}) for c in cyc], cyc
        self.port_phase, self.port_lmin = phase, lmin
        if self._late_inputs():
            return self._channels()
        self._early_versions(own, ckall)
        events = self._events()
        self._latch_inputs()
        self.chans = []
        key = {}
        # ports that clock something in their receiver get channels of their own: a
        # channel's clock phase applies to all its ports, and data of the same phase (a
        # bus beside the clock) may feed a combinational output before it
        clockish = set()
        for b2, mn in self.mods.items():
            ckp = self._ckports(mn)
            for r in self.pin[b2]:
                if r[0] == "bnd" and r[1] in ckp:
                    clockish.add((r[4][0], r[4][1], b2))
        for (a, b2) in sorted(self.reads):
            byph = collections.defaultdict(list)
            for pn in sorted(self.reads[(a, b2)]):
                byph[(phase[(a, pn)], (a, pn, b2) in clockish, self.latchlate.get((b2, (a, pn)), (0, 0)))].append(pn)
            mports = self.post["modules"][self.mods[a]]["ports"]
            for (ph, _, late), ports in sorted(byph.items()):
                for pn in ports:
                    key[(a, b2, pn)] = len(self.chans)
                self.chans.append({"src": a, "dst": b2, "ports": ports,
                                   "layout": {pn: (0, len(mports[self.early.get((a, pn), pn)]["bits"])) for pn in ports},
                                   "spec": sorted(set().union(*(events[(a, pn)] for pn in ports))), "phase": ph, "depth": ph[1], "late": late,
                                   "lmin": min(lmin[(a, pn)] for pn in ports)})
        self._layouts()
        for ch in self.chans:
            ds, cs = set(), {}
            for pn in ch["ports"]:
                comb, ck = pdeps[(ch["src"], pn)]
                for (sp_, spn) in comb:
                    ds.add(key[(sp_, ch["src"], spn)])
                for (sp_, spn), dl in ck.items():
                    j = key[(sp_, ch["src"], spn)]
                    cs[j] = max(cs.get(j, 0), dl)
            ch["deps"] = sorted(ds)
            ch["ckdeps"] = sorted(cs)
        self.ncomb = sum(1 for ch in self.chans if ch["deps"])
        self._clock_inputs()

    def _layouts(self):
        """The bits of every message: what only this channel brings comes first ("own": its number of words), then what other channels
        bring other versions of (see _early_versions), in words of their own ("blocks": [(these channels, first word, words)]). A
        block is the same in all of its channels, so that one copy of the last values serves them all (see _stepper)."""
        by = collections.defaultdict(list)                 # (sender, receiver, signal) -> its channels
        for ci, ch in enumerate(self.chans):
            for pn in ch["ports"]:
                by[(ch["src"], ch["dst"], self.early.get((ch["src"], pn), pn))].append(ci)
        for ch in self.chans:
            sig, groups, off, lay, blocks = lambda pn: self.early.get((ch["src"], pn), pn), collections.defaultdict(list), 0, {}, []
            for pn in ch["ports"]:
                groups[tuple(by[(ch["src"], ch["dst"], sig(pn))])].append(pn)
            for cs, ports in sorted(groups.items(), key=lambda x: (len(x[0]) > 1, x[0])):
                off = (off + 63) // 64 * 64
                w0 = off // 64
                for pn in sorted(ports, key=sig):
                    lay[pn] = (off, ch["layout"][pn][1])
                    off += lay[pn][1]
                if len(cs) > 1:
                    blocks.append((cs, w0, (off + 63) // 64 - w0))
            ch["layout"], ch["bits"], ch["blocks"] = lay, off, blocks
            ch["own"] = blocks[0][1] if blocks else max(1, (off + 63) // 64)

    def _events(self):
        """The clock edges (clock, 1: it rises) at which every boundary port can change, and (-1, 0) for the reset (which changes
        at t = 0 and at its release only): its own ones and those of the boundary ports that it follows. Per port and not per
        channel, and without the resets (see _trace): one signal that changes at falling edges (a primary input that reaches
        an output, a flop on the other edge) would otherwise make a whole design's messages travel twice per cycle."""
        ev, users = {}, collections.defaultdict(list)
        for n, (comb, ck) in self.port_deps.items():
            ev[n] = e = set()
            for it in self.support[n]:
                if it[0] == "clk":
                    c = self.clocks.index(it[1])
                    e |= {(c, 0), (c, 1)} if it[2] is None else {(c, it[2])}
                elif it[0] in ("pi", "ckpi"):
                    e.add((self.dom[it[1]], 0))
                elif it[0] in ("reset", "rstdata", "ckreset"):
                    e.add((-1, 0))
                elif it[0] == "clockdata":
                    e |= {(self.clocks.index(it[1]), 0), (self.clocks.index(it[1]), 1)}
            for d in {*comb, *ck}:
                users[d].append(n)
        work = list(ev)
        while work:
            d = work.pop()
            for n in users.get(d, ()):
                if not ev[d] <= ev[n]:
                    ev[n] |= ev[d]
                    work.append(n)
        self.port_events = ev                              # (used by tools/autosplit.py)
        return ev

    def _source(self, p, P):
        "The run of self.pin behind bit P (named as in _netsup) of partition p's inputs, and the position of that bit in its source."
        if p not in self._runs:
            self._runs[p] = collections.defaultdict(list)
            for r in self.pin[p]:
                if r[0] != "early":
                    self._runs[p][r[1]].append(r)
        nm, i = pname(P), int(P.rsplit("#", 1)[1]) if "#" in P else 0
        return next((r, (r[5] or 0) + i - r[2]) for r in self._runs[p][nm] if r[2] <= i < r[2] + r[3])

    def _root(self, p, P):
        "What bit P of partition p's inputs is a copy of, clock gates included, and whether it is inverted."
        r, i = self._source(p, P)
        if r[0] != "bnd":
            return (r[0], r[4]), 0
        a, pn = r[4]
        M, _, inbit = self._modinfo(self.mods[a])
        x = M["ports"][pn]["bits"][i]
        if not isinstance(x, int):
            return ("const", None), 0
        y, inv = self._galias(self.mods[a], x)
        if y not in inbit:
            return ("net", a, y), inv
        b = M["ports"][inbit[y]]["bits"]
        q, v = self._root(a, f"{inbit[y]}#{b.index(y)}" if len(b) > 1 else inbit[y])
        return q, inv ^ v

    def _canon(self, p, x):
        """(Number of the function that net bit x of partition p's module is, whether it is inverted). Copies of the same logic in
        other partitions have the same one: a clock multiplexer, say, that every partition has for itself."""
        memo, ids = self._cnmemo
        if not isinstance(x, int):
            return ids.setdefault(("const", x), len(ids)), 0
        mn = self.mods[p]
        y, inv = self._galias(mn, x)
        if (p, y) not in memo:
            memo[(p, y)] = ids.setdefault(("net", p, y), len(ids)), 0       # (what it is if nothing better is known, or in a loop)
            M, drv, inbit = self._modinfo(mn)
            f = None
            if y in inbit:
                b = M["ports"][inbit[y]]["bits"]
                r, i = self._source(p, f"{inbit[y]}#{b.index(y)}" if len(b) > 1 else inbit[y])
                f = self._canon(r[4][0], self.post["modules"][self.mods[r[4][0]]]["ports"][r[4][1]]["bits"][i]) if r[0] == "bnd" else (r[0], r[4], 0 if r[0] == "const" else i)
            elif y in drv:
                cn, opn = drv[y]
                c = M["cells"][cn]
                t, con = c["type"], c["connections"]
                if t in self.post["modules"]:
                    sup = sorted(self._instsup(t, con, opn, y, 2), key=str)
                    if sup and all(it[0] == "in" for it in sup):
                        f = (t, opn, con[opn].index(y)) + tuple(self._canon(p, z) for it in sup for z in pbits(con, it[1]))
                elif t not in SEQ_TYPES:
                    k = self._bitkids(mn, cn, opn, y)
                    at = None if k is not None else con[opn].index(y)
                    k = [z for pn, d in sorted(c.get("port_directions", {}).items()) if d == "input" for z in con[pn]] if k is None else k
                    f = (t, str(sorted(c.get("parameters", {}).items())), at) + tuple(self._canon(p, z) for z in k)
            if f is not None:
                memo[(p, y)] = f if isinstance(f[0], int) else (ids.setdefault(f, len(ids)), 0)
        n, v = memo[(p, y)]
        return n, inv ^ v

    def _clocksof(self, p, x):
        """The clocks of the registers that net bit x of partition p's module follows, those of other partitions too: {(number of the
        clock's function, see _canon, edge, dl)}. (None, ...): something else."""
        memo = self._cnmemo[0]
        if ("clocks", p, x) not in memo:
            memo[("clocks", p, x)] = set()                   # (a loop adds nothing)
            out = set()
            for it in self._netsup(self.mods[p], x, 3) if isinstance(x, int) else ():
                if it[0] == "net":
                    n, inv = self._canon(p, it[1])
                    out.add((n, None if it[2] is None else it[2] ^ inv, it[3]))
                elif it[0] == "in":
                    r, i = self._source(p, it[1])
                    if r[0] == "bnd":
                        out |= self._clocksof(r[4][0], self.post["modules"][self.mods[r[4][0]]]["ports"][r[4][1]]["bits"][i])
                    elif r[0] != "const":
                        out.add((None, r[0], r[4]))
            memo[("clocks", p, x)] = out
        return memo[("clocks", p, x)]

    def _behind(self, n, clocks=False):
        "Boundary port n and those that it follows combinationally (clocks: or through registers they clock)."
        seen, stk = {n}, [n]
        while stk:
            comb, ck = self.port_deps[stk.pop()]
            new = (comb | set(ck) if clocks else comb) - seen
            seen |= new
            stk += new
        return seen

    def _late_inputs(self):
        """Data inputs change right after their clock has fallen, after all clock events of that moment (see the test bench in
        verilator_ref.py). Usually no logic samples anything then, and a partition can take them over with the events of
        level 0. But if a derived clock can have an edge at the same moment (its divider works on falling edges, or on
        another input clock), what samples an input on that clock must still see the value from before. Such an input is an
        event of its own level, above those of all clocks: self.latein = {input: level}. True if there are any new ones.
        The reset is released at such a moment too, and is one of them if a clock from another partition can have an edge then."""
        if self.latein:
            return False
        phase, sup, reset = self.port_phase, self.support, self.reset[0] if self.reset else None
        found, top = {}, max(P[0] for P in phase.values()) if phase else 0

        def meets(n, nm):
            "Can boundary port n change with a clock at the moment at which input nm changes?"
            own = self.clocks[self.dom[nm]]
            return any(it[0] == "clockdata" or it[0] == "clk" and (it[1] != own or it[2] != 1) for x in self._behind(n, True) for it in sup[x])
        for b, mn in self.mods.items():
            ckp, runs = self._ckports(mn), collections.defaultdict(list)
            for r in self.pin[b]:
                runs[r[1]].append(r)
            for r in self.pin[b]:
                if r[0] != "bnd" or r[1] not in ckp:
                    continue
                top = max(top, phase[r[4]][0] + ckp[r[1]][1])
                its = {it for n in self._behind(r[4], True) for it in sup[n]}
                falls = {it[1] for it in its if it[0] == "clk" and it[2] != 1 or it[0] == "clockdata"}
                other = {it[1] for it in its if it[0] in ("clk", "clockdata")}
                if phase[r[4]][0] + ckp[r[1]][1] < 1:
                    continue
                if (self.clocks[0] in falls or other - {self.clocks[0]}) and any(q[0] == "reset" for q in self.pin[b]):
                    found[reset] = 1
                sampled = {q for P in self._sampled(b, {r[1]}) for q in runs[P]}
                # (nor may the edges of the clocks that data inputs make come before those of this one, see _pin_clocks)
                for nm in self.pinall and self.pinck.get(b, set()) | {x for q in sampled if q[0] == "bnd" for n in self._behind(q[4], True)
                                                                      for it in sup[n] if it[0] in ("ckpi", "ckreset")
                                                                      for x in [it[1] if it[0] == "ckpi" else reset] if x in self.pinall}:
                    own = self.clocks[self.dom.get(nm, 0)]
                    if own in falls or other - {own}:
                        found[nm] = 1
                for q in sampled:
                    for nm in {q[4]} if q[0] == "pi" else {it[1] for n in self._behind(q[4]) for it in sup[n] if it[0] in ("pi", "rstdata")} \
                            if q[0] == "bnd" else ():
                        own = self.clocks[self.dom.get(nm, 0)]
                        if own in falls or other - {own}:
                            found[nm] = 1
            # ... nor may a latch see it before another partition's enable closes the latch in this moment (or the enable before the data)
            for E, D in self._latches(mn).items():
                es, ds = ([self._source(b, it[1])[0] for it in X if it[0] != "rst" and (it[0] == "in" or it[3] == 0)] for X in (E, D))
                for r, others in [(r, es) for r in ds] + [(r, es + ds) for r in es]:
                    if r[0] == "pi" and any(q[0] == "bnd" and meets(q[4], r[4]) for q in others):
                        found[r[4]] = 1
        for _ in found and self.mods:                    # (the inputs that open a latch, and those that are its data, together)
            for b, mn in self.mods.items():
                for E, D in self._latches(mn).items():
                    ns = {r[4] for it in E | D if it[0] == "in" or it[0] == "clk" and it[3] == 0 for r in [self._source(b, it[1])[0]] if r[0] == "pi"}
                    found.update(dict.fromkeys(ns if ns & set(found) else (), 1))
        if found and reset:                              # (it changes together with the data inputs)
            found[reset] = 1
        found.update(dict.fromkeys(self.pinall if found else (), 1))
        if set(found) == {reset} and os.environ.get("HDLPDES_OPT"):      # (no late events there: wrong for a divider without a reset)
            found = {}
        self.latein = {nm: top + 1 for nm in sorted(found)}
        names = sorted(set(found) - {reset})
        if names:
            self.notes.append(f"{len(names)} data input(s) can change at the same moment as a derived clock that samples them: they "
                              f"are applied after all clock events of a time step ({', '.join(names)[:200]})")
        return bool(found)

    def _pin_clocks(self):
        """Data inputs (and the reset) can make clock edges: an input that is a clock and was not declared as one, the select of a
        clock multiplexer, the enable of a gate without a latch. They change right after their own clock has fallen, and the
        test bench evaluates its model in between (see verilator_ref.py). So a partition with registers on such a clock evaluates
        the falling clock, applies its inputs, and settles before it takes anything that other partitions send
        at this moment (self.pinck: {partition: these inputs}; self.pinall: those of all partitions). What the registers take must have
        been there before (see _pin_ties). Enables of clock gates do no harm: the gate is 0 when its clock has fallen."""
        self._fixmemo, self.pinck, self.pinat = {}, {}, {}
        for p, mn in self.mods.items():
            for c in self.clocks:
                pins = {P: x for P in self._ckbits(mn) for x in [self._frompins(p, P, c)] if x}
                for P in set(pins) & self._loose(mn, (p, c)) if pins else ():
                    self.pinat.setdefault(p, {})[P] = c, pins[P]
                    if self._source(p, P)[0][0] != "bnd":
                        self.pinck.setdefault(p, set()).update(pins[P])
        self.pinall = set().union(*self.pinck.values())

    def _pin_ties(self):
        """Registers on a clock that a data input makes (see _pin_clocks) see what follows the inputs of the design at once, and what
        the clock that has just fallen has changed. From another partition both would come too late: then the two have to be
        one, and so have the logic that makes such a clock and its registers: [(partition, the other one, the inputs)]."""
        ties = {}

        def moves(n, c):
            "Can boundary port n change with the inputs, or with a clock, at the moment when clock c falls? (Another clock can have any edge then.)"
            return any(it[0] in ("pi", "rstdata") for y in self._behind(n) for it in self.support[y]) or \
                any(it[0] == "clockdata" or it[0] == "clk" and (it[1] != c or it[2] != 1) for y in self._behind(n, True) for it in self.support[y])
        for p, at in self.pinat.items():
            data = self._ckdata(self.mods[p])
            for P, (c, names) in at.items():
                r = self._source(p, P)[0]
                for n in {r[4]} if r[0] == "bnd" else {q[4] for q in self.pin[p] if q[0] == "bnd" and q[1] in data.get(P, ()) and moves(q[4], c)}:
                    if n[0] != p:
                        ties.setdefault((p, n[0]), set()).update(names)
        return [(p, q, sorted(x)) for (p, q), x in sorted(ties.items())]

    def _frompins(self, p, P, c, seen=()):
        "The data inputs (and the reset) that can change bit P of partition p's inputs at once, right after their clock c has fallen."
        r, i = self._source(p, P)
        if r[0] in ("pi", "reset"):
            return {r[4]} if self.clocks[self.dom.get(r[4], 0)] == c else set()
        if r[0] != "bnd" or (p, P) in seen:
            return set()
        m = self.mods[r[4][0]]
        x = self.post["modules"][m]["ports"][r[4][1]]["bits"][i]
        if not isinstance(x, int) or self._fixed(m, (r[4][0], c), x) is not None:
            return set()
        return set().union(*(self._frompins(r[4][0], it[1], c, (*seen, (p, P))) for it in self._netsup(m, self._galias(m, x)[0], 2) if it[0] == "in"))

    def _loose(self, m, env):
        "The input bits of module m that reach a clock in it at once, and one that is not held by what is known (env, see _fixed)."
        if ("loose", m, env) not in self._fixmemo:
            nets, mods = set(), self.post["modules"]
            for c in mods[m]["cells"].values():
                t, con = c["type"], c["connections"]
                if t in self.EDGE or t in self.ASYNC:
                    nets.add(con["CLK"][0])
                elif t == "$mem_v2":
                    nets |= {*con["WR_CLK"], *(x for x, on in zip(con["RD_CLK"], c["parameters"]["RD_CLK_ENABLE"][::-1]) if on == "1")}
                elif t in mods and self._ckbits(t):
                    e = {(q, self._fixed(m, env, x)) for q in self._ckbits(t) for x in pbits(con, q)}
                    nets |= {x for q in self._loose(t, frozenset(y for y in e if y[1] is not None)) for x in pbits(con, q)}
            self._fixmemo[("loose", m, env)] = {it[1] for x in nets if isinstance(x, int) and self._fixed(m, env, x) is None
                                                for it in self._netsup(m, self._galias(m, x)[0], 2) if it[0] == "in"}
        return self._fixmemo[("loose", m, env)]

    def _fixed(self, m, env, x, deep=0):
        """The value of net bit x of module m if what is known decides it, else None. env: a frozenset of (input bit, value), or (partition, clock)
        for the module of a partition right after this clock has fallen."""
        if not isinstance(x, int):
            return int(x) if x in ("0", "1") else None
        memo = self._fixmemo.setdefault((m, env), {})
        if x in memo or deep > 100:
            return memo.get(x)
        memo[x] = None                                       # (what it stays in a loop, or behind a register)
        M, drv, inbit = self._modinfo(m)
        if x in inbit:
            b = M["ports"][inbit[x]]["bits"]
            P = f"{inbit[x]}#{b.index(x)}" if len(b) > 1 else inbit[x]
            if isinstance(env, frozenset):
                memo[x] = dict(env).get(P)
                return memo[x]
            r, i = self._source(env[0], P)
            if r[0] == "bnd":
                a = self.mods[r[4][0]]
                memo[x] = self._fixed(a, (r[4][0], env[1]), self.post["modules"][a]["ports"][r[4][1]]["bits"][i], deep + 1)
            else:
                memo[x] = 0 if (r[0], r[4]) == ("clock", env[1]) else r[4] if r[0] == "const" else None
            return memo[x]
        cn, opn = drv.get(x, (None, None))
        if cn is None:
            return None
        c = M["cells"][cn]
        t, con = c["type"], c["connections"]
        if t in self.post["modules"]:
            i = con[opn].index(x)
            e = {(it[1], self._fixed(m, env, y, deep + 1)) for it in self._instsup(t, con, opn, x, 2) if it[0] == "in" for y in pbits(con, it[1])}
            memo[x] = self._fixed(t, frozenset(y for y in e if y[1] is not None), self.post["modules"][t]["ports"][opn]["bits"][i], deep + 1)
            return memo[x]
        kind = t.strip("$_").lower()
        if kind not in ("and", "or", "not", "nand", "nor", "xor", "xnor", "pos", "buf", "mux", "logic_and", "logic_or", "logic_not", "reduce_and",
                        "reduce_or", "reduce_bool"):
            return None
        k = self._bitkids(m, cn, opn, x)
        k = [y for pn in "ABS" for y in con.get(pn, [])] if k is None else k
        v = [self._fixed(m, env, y, deep + 1) for y in k] + [0] * (kind in ("and", "nand") and len(k) < 2)

        def some(v):
            return 1 if 1 in v else None if None in v else 0
        if kind == "mux":
            r = v[v[2]] if v[2] is not None else v[0] if v[0] == v[1] else None
        elif kind in ("pos", "buf", "not"):
            r = v[0] if v else 0
        elif kind in ("xor", "xnor"):
            r = None if None in v else sum(v) & 1
        elif kind in ("and", "nand", "reduce_and"):
            r = 0 if 0 in v else None if None in v else 1
        elif kind == "logic_and":
            w = some(v[:len(con["A"])]), some(v[len(con["A"]):])
            r = 0 if 0 in w else None if None in w else 1
        else:
            r = some(v)
        memo[x] = r if r is None or kind not in ("not", "nand", "nor", "xnor", "logic_not") else 1 - r
        return memo[x]

    def _early_versions(self, own, ckall):
        """A value that follows clocks of several levels (registers on two of them, or on a clock that is switched
        between a primary and a derived one) changes several times in a time step. Its message carries the last value.
        Logic of another partition that a derived clock runs in between samples what the levels below gave it, in the
        monolithic model as well as in hardware with matched clock paths. A value that is sampled like that is published
        after the last change below that level too: a boundary port of its own, "<port>~<level>" (self.early: its
        signal), with a phase, dependencies and a channel as any other. Its receiver writes both to the same input
        (runs of the kind "early" in self.pin). own: the levels of the clocks that a port follows itself; ckall: the
        boundary clocks it follows, {((partition, port), levels it is behind)}."""
        phase, lmin, pdeps, base = self.port_phase, self.port_lmin, self.port_deps, self.port_base
        self.early, self.nover, cyclic = {}, [], getattr(self, "cyclic", set())
        multi = {n for n in phase if lmin[n] < phase[n][0]}
        if not multi or self.k == 1:
            return
        memo, clk = {}, {}

        def follows(n):
            "Port n changes with some clock (not only with primary inputs, after all clocks' events, and resets)."
            if n not in clk:
                clk[n] = False
                clk[n] = bool(own.get(n)) or any(follows(m) for m in pdeps[n][0] | set(pdeps[n][1]) if m in pdeps)
            return clk[n]

        def below(n, L):
            "Phase of the last change of port n at a level below L (None: none)."
            if (n, L) in memo:
                return memo[(n, L)]
            memo[(n, L)] = None                  # (a cycle: reported by _channels)
            if phase[n][0] < L:
                r = phase[n] if follows(n) else None
            else:
                at = [(lv, 0) for lv in own[n] if lv < L]
                for m in pdeps[n][0]:
                    q = below(m, L)
                    at += [(q[0], q[1] + 1)] if q else []
                for m, dl in ckall.get(n, ()):
                    at += [(phase[m][0] + dl, 0)] if phase[m][0] + dl < L else []
                r = max(at + [(0, 0)]) if at else None    # (what follows a primary clock itself: with level 0, which no logic samples between)
            memo[(n, L)] = r
            return r

        def levels(n):
            "The levels of a time step at which port n can change, from 0 on."
            L, out = phase[n][0], set()
            while L >= 0:
                out.add(L)
                q = below(n, L)
                L = q[0] if q and q[0] < L else -1
            return out

        def version(n, L):
            "The port that carries port n's value after the levels below L."
            return n if phase[n][0] < L else (n[0], f"{n[1]}~{below(n, L)[0] + 1}")
        want = collections.defaultdict(set)      # (port, level) -> its readers

        def inner(n, L):
            """Registers behind port n are run at level L or later, by a clock derived in their partition that is not looped back: then
            all in the same eval, and there is no value from before."""
            return any(it[0] == "clk" and it[3] > (1 if n[0] in cyclic else max(1, L)) for it in self.support[n])

        def request(n, L, b):
            L = below(n, L)[0] + 1
            new = (n, L) not in want
            want[(n, L)].add(b)
            for m in pdeps[n][0] if new else ():
                if phase[m][0] >= L and below(m, L):
                    request(m, L, n[0])
        for b, mn in self.mods.items():
            src = collections.defaultdict(set)
            for r in self.pin[b]:
                if r[0] == "bnd" and r[4] in multi:
                    src[r[1]].add(r[4])
            if not src:
                continue
            for E, D in self._latches(mn).items():       # a latch keeps the value from before the level at which it is closed
                es, ds = ({r[4] for it in X if it[0] != "rst" and (it[0] == "in" or it[3] == 0) for r in [self._source(b, it[1])[0]] if r[0] == "bnd"}
                          for X in (E, D))
                es = {n for n in es if self._cklevels(*n) != {-1}}                   # (without copies of a primary clock)
                for L in sorted({L for n in es for L in levels(n) if L > 0}):
                    for n in sorted(es | ds):
                        if phase[n][0] >= L and below(n, L):
                            request(n, L, b)
            ckp, at = self._ckports(mn), collections.defaultdict(set)
            for r in self.pin[b]:
                if r[0] == "bnd" and r[1] in ckp:
                    at[phase[r[4]][0] + ckp[r[1]][0]].add(r[1])
            for L, cps in at.items():
                for P in sorted(self._sampled(b, cps)) if L > 0 else ():
                    for n in sorted(src.get(P, ())):
                        if phase[n][0] >= L and below(n, L):
                            request(n, L, b)
        self.nover = [(n, rs) for (n, L), rs in sorted(want.items()) if inner(n, L)]
        for (n, L), rs in sorted(want.items()):
            (a, pn), v = n, version(n, L)
            lv = [x for x in own[n] if x < L]
            self.early[v] = pn
            phase[v], lmin[v] = below(n, L), min(lmin[n], below(n, L)[0])
            pdeps[v] = ({version(m, L) for m in pdeps[n][0] if below(m, L)},
                        {m: max(d for q, d in ckall[n] if q == m and phase[m][0] + d < L)
                         for m, dl in ckall.get(n, ()) if phase[m][0] + dl < L})
            base[v] = (max((max(lv), 0), (0, 0)), min(lv)) if lv else None
            self.support[v] = {it for it in self.support[n] if it[0] == "clk" and it[3] - 1 < L or it[0] == "clockdata"}
            for b in rs:
                self.reads[(a, b)].add(v[1])
                self.pin[b] += [("early",) + r[1:4] + (v,) + r[5:] for r in self.pin[b] if r[0] == "bnd" and r[4] == n]
        if self.early:
            self.notes.append(f"{len(self.early)} boundary value(s) change at several levels of a time step and are also published in "
                              "between, for logic on derived clocks that samples them there")

    def _clock_inputs(self):
        """Per partition: input channels that clock its logic (derived clocks from other
        partitions) and input channels that reach a latch. A clock input X makes the
        partition evaluate at phase (level(X) + 1, 0), after the step's messages of every
        input below that phase; a latch input makes it evaluate after X's phase."""
        bykey = {}
        for ci, ch in enumerate(self.chans):
            for pn in ch["ports"]:
                bykey[(ch["src"], ch["dst"], pn)] = ci
        self.ckin, self.latchin, self.ckcascade, self.mixedck, self.localck = {}, {}, {}, [], []
        for p, mn in self.mods.items():
            ckp = self._ckports(mn)
            ck = {}
            casc = 0
            for r in self.pin[p]:
                lo_hi = ckp.get(r[1])
                if r[0] == "clock" and lo_hi:
                    casc = max(casc, lo_hi[1] - 1)
                if r[0] not in ("bnd", "early"):
                    continue
                ci = bykey[(r[4][0], p, r[4][1])]
                if lo_hi and r[0] == "bnd":
                    lo, hi = ck.get(ci, lo_hi)
                    ck[ci] = (min(lo, lo_hi[0]), max(hi, lo_hi[1]))
                    lv = self._cklevels(*r[4])
                    if len(lv) > 1:
                        self.mixedck.append((r[4][0], r[4][1], p))
                    elif lv == {-1} and r[4][0] != p and not os.environ.get("HDLPDES_NO_LOCAL_GATES"):
                        # a gated copy of a primary clock from another partition: the
                        # partition would evaluate on its messages; its clock gates and
                        # buffers are duplicated here instead (only the enables cross)
                        self.localck.append((r[4][0], r[4][1], p))
            self.ckin[p], self.ckcascade[p] = ck, casc
        self.latchorder = {}
        for p, ns in self.latchpin.items():
            self.latchin[p] = {bykey[(a, p, pn)] for a, pn in ns}
            self.latchorder[p] = {(bykey[(a, p, pn)], bykey[(b, p, qn)]) for (a, pn), (b, qn) in self.latchpairs[p]}

    def _latch_inputs(self):
        """What the latches of the partitions need, from the clock edges that close them and those that change their data. A latch
        has to see its data before it closes, but an eval settles changed inputs together with the new levels of the clocks.
        (What registers close needs no more than what these sample: they change after the inputs are settled, see _regshut.)
        - Data that changes right after the edge that closes the latch, as the enable of a clock gate does, can wait: the
          edge that opens the latch settles it.
        - Other data from another partition gets an eval of its own, at the phase after it, and so does an enable from
          another partition (self.latchpin: {partition: these ports}).
        - A partition with other data of its own (registers on another edge or clock, primary inputs that change after the last
          eval before the edge) settles everything that is pending or was put off before anything of the next time step
          (self.openlatch: {partition: (whether a data input or the reset closes such a latch, what they are)}), and before it
          applies an enable from another partition in the same time step (self.latchshut: {partition: these ports}).
        - So does a partition with a latch that a data input can close in the moment in which something else has opened it: it is
          open for as long as the clocks have changed and the inputs have not.
        If an enable changes in the same moment as the data, at the same level, the monolithic model's latch keeps what it had. So data
        from a channel is not applied before an enable of its level that comes through another one, nor one such enable before the others,
        unless the edge that closes the latch triggers the registers that the data comes from: then the latch is closed already
        (self.latchpairs: {partition: {(port, enable)}}, self.latchlate: {(partition, port): the phase at which it is applied therefore}).
        Registers of the same partition change before that enable is there: then the two partitions have to be one (self.latchtie:
        [(partition, that of the enable)]), and a clock that the partition loops back is not looped back (self.looptie: {(partition,
        its output port)}, see _free_loops).
        The assertion of the reset at time 0 is not covered: it changes all registers with an asynchronous reset in one moment, whatever
        clocks they have. What a latch keeps that it closes then is a leftover of the zeros that a simulation starts with. Registers of
        this partition close it before anything that comes from others (see _stepper). A run says whether the reset changed enables from
        other partitions, or data that follows the inputs of the design at once (self.latchens: {partition: these ports})."""
        self.latchpin, self.openlatch, self.latchpairs, self.latchlate, self.looptie, ties = {}, {}, {}, {}, set(), set()
        self.latchens, self.latchshut = {}, {}
        early = collections.defaultdict(list)
        for v, pn in self.early.items():
            early[(v[0], pn)].append(v)

        def events(n):
            return {e for e in self.port_events[n] if e[0] >= 0}

        def meet(a, b):
            "Can edges a and b be at the same time? (Those of two clocks can.)"
            return any(c != d or e == f for c, e in a for d, f in b)

        def level(n):
            return self.port_phase[n][0]

        def follows(n):
            "Is there a combinational path from a data input, or from the reset, to port n?"
            return any(it[0] in ("pi", "rstdata") for x in self._behind(n) for it in self.support[x])
        for p, mn in self.mods.items():
            need, opens, pairs, closers, own = set(), set(), set(), set(), {r[4] for r in self.pin[p] if r[0] == "clock"}
            self.latchens[p] = set()
            mine = {r[4] for r in self.pin[p] if r[0] == "early"}
            ckp, lo = self._ckports(mn), {}              # by how many levels the first eval on a clock from a channel comes after it
            for r in self.pin[p]:
                if r[0] == "bnd" and r[1] in ckp:
                    lo[r[4]] = min(lo.get(r[4], ckp[r[1]][0]), ckp[r[1]][0])

            def versions(n):
                return [n] + [v for v in early[n] if v in mine]

            def tie(n):
                (self.looptie if n[0] == p else ties).add(n if n[0] == p else (p, n[0]))
            for E, D in self._latches(mn).items():
                E0 = {it for it in E if it[3] == 0 and self._root(p, it[1])[0][0] != "const"}         # (what it follows at once)
                if not E0:
                    continue
                shut = {(self._root(p, it[1])[0], None if it[2] is None else 1 ^ it[2] ^ self._root(p, it[1])[1]) for it in E0}
                srcs = {self._source(p, it[1])[0] for it in E0}
                kinds = {r[0] for r in srcs}
                if kinds & {"pi", "reset"} and len({self.dom.get(r[4], 0) if r[0] in ("pi", "reset") else r[4] for r in srcs}) > 1:
                    opens.add((True, f"opened and closed by {', '.join(sorted({str(r[4]) if r[0] != 'bnd' else 'p%d.%s' % r[4] for r in srcs}))}"))
                (what, edge), one = min(shut, key=str), len(shut) == 1 and None not in {e for _, e in shut}
                at = {(self.clocks.index(what[1]), edge)} if one and what[0] == "clock" else set()   # the clock edge that closes it
                # its enables from channels: {port: (the lowest and the highest level at which it changes, the edges at which it can close the latch)}
                ens = {n: (-1 if self._cklevels(*n) == {-1} else self.port_lmin[n], level(n), at if at and E == E0 else events(n))
                       for it in E0 for r in [self._source(p, it[1])[0]] if r[0] == "bnd" for n in [r[4]]}
                need |= set(ens)
                self.latchens[p] |= {n for n in ens if (-1, 0) in self.port_events[n]}
                if any(it[0] == "clk" and it[3] > 0 for it in E):
                    self.latchens[p] |= {r[4] for it in D if it[0] == "in" for r in [self._source(p, it[1])[0]] if r[0] == "bnd" and follows(r[4])}
                closes = {(None,) if q is None else (self._canon(p, q[1])[0], q[2] ^ self._canon(p, q[1])[1], 1) for q in self._lmemo[("shut", mn)][E]}
                pis = [any(it[0] != "rst" and self._source(p, it[1])[0][0] == "pi" for it in X) for X in (E0, E0 | D)]
                for n, (a, b, _) in ens.items():
                    if a < 0 <= b and self._cklevels(*n) != {-1} or pis[1] and follows(n):
                        tie(n)                           # (there is no message between the levels -1 and 0, and none that is in step with an input)

                def order(d, ev):
                    "Port d, which changes at the edges ev, is not applied before the enables of its level."
                    for n, (a, b, shuts) in ens.items():
                        if n == d or b < 0 or not meet(ev, shuts):
                            continue
                        if self.port_lmin[d] < 0 and (a < 0 or a == 0 <= level(d)):
                            tie(n)
                        pairs.update((x, y) for x in versions(d) for y in versions(n)
                                     if level(x) == level(y) or a < 0 and y == n and level(x) < b)
                for n in ens:
                    order(n, events(n))
                for it in E | D:
                    r, _ = self._source(p, it[1])
                    if it in E and (it[3] == 0 or r[0] == "const"):
                        continue
                    if r[0] in ("const", "reset") or r[0] == "clock" and it[0] == "in":                # (the reset: see _stepper)
                        continue
                    if it[0] == "in" and r[0] == "bnd":
                        if not (at and kinds == {"clock"} and events(r[4]) <= at):
                            need.add(r[4])
                            x = self.post["modules"][self.mods[r[4][0]]]["ports"][r[4][1]]["bits"][self._source(p, it[1])[1]]
                            if len(closes) != 1 or self._clocksof(r[4][0], x) != closes:
                                order(r[4], events(r[4]))
                                if pis[0] and follows(r[4]):
                                    tie(r[4])
                        continue
                    if it[0] == "in":                        # a data input: it changes right after its clock has fallen
                        ok = at and kinds == {"clock"} and r[4] not in self.latein and self.clocks[self.dom[r[4]]] == what[1] and \
                            (edge == 0 or own == {what[1]} and not self._falling(p))
                    elif r[0] == "pi":
                        ok = False
                    else:                                    # registers of this partition
                        c, inv = self._root(p, it[1])
                        ev = events(r[4]) if c[0] != "clock" else \
                            {(self.clocks.index(c[1]), e) for e in ((0, 1) if it[2] is None else (it[2] ^ inv,))}
                        ok = at and kinds == {"clock"} and ev <= at or one and c == what and it[2] is not None and it[2] ^ inv == edge
                        L = (level(r[4]) if r[0] == "bnd" else -1) + it[3]
                        for n, (a, b, shuts) in ens.items():
                            if a <= L <= b and meet(ev, shuts) and (it in E or not ok):
                                tie(n)
                    if not ok and it in D:
                        opens.add((bool(kinds & {"pi", "reset"}), f"closed by {' '.join(map(str, what[1:]))}, data from "
                                   f"{'registers on ' if it[0] == 'clk' else ''}{r[4] if r[0] != 'bnd' else 'p%d.%s' % r[4]}"))
                        closers |= set(ens)
            need, closers = (x | {r[4] for r in self.pin[p] if r[0] == "early" and (r[4][0], self.early[r[4]]) in x} for x in (need, closers))
            self.latchpin[p], self.latchpairs[p], self.latchshut[p] = need, pairs, closers
            if opens:
                self.openlatch[p] = (any(x for x, _ in opens), sorted(x for _, x in opens))

            def first(n):
                return (level(n) + lo[n], 0) if n in lo else (level(n), self.port_phase[n][1] + 1)
            when, again = {n: first(n) for x in pairs for n in x}, True
            while again:
                again = False
                for d, n in pairs:
                    if when[d] < when[n]:
                        when[d], again = when[n], True
            self.latchlate.update({(p, n): P for n, P in when.items() if P > first(n)})
        self.latchtie = sorted(ties)
        if self.latchlate:
            self.notes.append(f"{len(self.latchlate)} value(s) for latches wait for an enable that changes in the same moment")

    def _level_ties(self):
        """Values that follow the level of a primary clock at once (it opens a latch, or is read as data) and are taken by flip-flops at
        that same edge. In one model an eval settles the logic behind its inputs before a clock edge triggers anything, so they
        take the new value. From another partition it would come too late: [(partition of the flip-flops, that of the value,
        [these and those on the way])]."""
        lead, runs = {}, {p: collections.defaultdict(list) for p in self.mods}
        for p in self.mods:
            for r in self.pin[p]:
                runs[p][r[1]].append(r)

        def clocks(p, P, e):
            "The edges of primary clocks at which bit P of partition p's inputs changes (or has edge e)."
            nm, i = pname(P), int(P.rsplit("#", 1)[1]) if "#" in P else 0
            return {(self.clocks.index(r[4]), x) for r in runs[p][nm] if r[0] == "clock" and r[2] <= i < r[2] + r[3] for x in ((0, 1) if e is None else (e,))}
        for n, sup in self.support.items():
            if any(it[0] == "clockdata" for it in sup) and n[0] in self.mods and n[1] in self.post["modules"][self.mods[n[0]]]["ports"]:
                m = self.mods[n[0]]
                lead[n] = set().union(*(clocks(n[0], P, e) for x in self.post["modules"][m]["ports"][n[1]]["bits"] if isinstance(x, int) for P, e in self._lead(m, x)))
        users = collections.defaultdict(list)
        for n, (comb, _) in self.port_deps.items():
            for d in comb:
                users[d].append(n)
        via, work = {n: {n[0]} for n in lead}, [n for n in lead if lead[n]]
        while work:                                      # what follows such a value in other partitions
            d = work.pop()
            for n in users[d]:
                old = lead.setdefault(n, set()), via.setdefault(n, {n[0]})
                if not (lead[d] <= old[0] and via[d] <= old[1]):
                    lead[n], via[n] = old[0] | lead[d], old[1] | via[d]
                    work.append(n)
        out = {}
        for p, m in self.mods.items():
            if any(r[0] == "bnd" and lead.get(r[4]) for r in self.pin[p]):
                for (P, e), ds in self._taken(m).items():
                    for c, x in clocks(p, P, e):
                        for r in (r for d in ds for r in runs[p][d] if r[0] == "bnd"):
                            # (edges of two clocks can coincide, those of one cannot)
                            if r[4][0] != p and any(c2 != c or x2 == x for c2, x2 in lead.get(r[4], ())):
                                out.setdefault((p, r[4][0]), set()).update(via[r[4]] | {p})
        return [(p, q, sorted(ps)) for (p, q), ps in sorted(out.items())]

    def _lead(self, m, x):
        """What net bit x of module m follows at once: {(input port, None: any change of it; 1, 0: only when it rises, falls)} (named as in
        _netsup)."""
        key = ("lead", m, x)
        if key in self._amemo:
            return self._amemo[key] or set()
        self._amemo[key] = None                              # (a loop adds nothing)
        M, drv, inbit = self._modinfo(m)
        out, seen, stk = set(), set(), [x]
        while stk:
            y = stk.pop()
            if y in seen or not isinstance(y, int):
                continue
            seen.add(y)
            if y in inbit:
                pb = M["ports"][inbit[y]]["bits"]
                out.add((f"{inbit[y]}#{pb.index(y)}" if len(pb) > 1 else inbit[y], None))
                continue
            if y not in drv:
                continue
            cn, opn = drv[y]
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            if t in self.post["modules"]:
                v, bits = con.get(opn, []), self.post["modules"][t]["ports"][opn]["bits"]
                i = v.index(y) if y in v else -1
                for P, e in self._lead(t, bits[i]) if 0 <= i < len(bits) and isinstance(bits[i], int) else ():
                    if e is None:
                        stk += pbits(con, P)
                    else:
                        out |= {(it[1], it[2]) for z in pbits(con, P) for it in self._clockitems(m, z, e, 0) if it[3] == 0}
            elif t == "$dlatch":
                stk += con["D"]
                out |= {(it[1], it[2]) for it in self._clockitems(m, con["EN"][0], int(c["parameters"]["EN_POLARITY"], 2) & 1, 0) if it[3] == 0}
            elif t not in self.EDGE and t not in self.ASYNC:
                k = [z for z, _ in self._edges(m, y, False, 0)[1]] if t == "$mem_v2" else self._bitkids(m, cn, opn, y)
                stk += [z for pn, d in c.get("port_directions", {}).items() if d == "input" for z in con[pn]] if k is None else k
        self._amemo[key] = out
        return out

    def _taken(self, m):
        """What the flip-flops of module m take from its input ports at the edges of the clocks that reach them directly: {(input port
        of the clock, edge or None: either): {input port}} (clocks named as in _netsup)."""
        key = ("taken", m)
        if key in self._lmemo:
            return self._lmemo[key]
        res = self._lmemo[key] = collections.defaultdict(set)
        M = self.post["modules"][m]

        def add(ck, pol, bits):
            at = {(it[1], it[2]) for it in self._clockitems(m, ck, pol) if it[3] == 1}
            if at:
                d = {pname(it[1]) for y in bits if isinstance(y, int) for it in self._netsup(m, y) if it[0] == "in"}
                for a in at:
                    res[a] |= d
        for c in M["cells"].values():
            t, con, par = c["type"], c["connections"], c["parameters"]
            if t in self.EDGE or t in self.ASYNC:
                add(con["CLK"][0], int(par["CLK_POLARITY"], 2) & 1, [y for pn, d in c["port_directions"].items() if d == "input" and pn != "CLK" for y in con[pn]])
            elif t == "$mem_v2":
                ab, wd = int(par["ABITS"], 2), int(par["WIDTH"], 2)
                for w in range(int(par["WR_PORTS"], 2)):
                    add(con["WR_CLK"][w], int(par["WR_CLK_POLARITY"], 2) >> w & 1,
                        con["WR_ADDR"][w * ab:(w + 1) * ab] + con["WR_DATA"][w * wd:(w + 1) * wd] + con["WR_EN"][w * wd:(w + 1) * wd])
                for r in range(int(par["RD_PORTS"], 2)):
                    if int(par["RD_CLK_ENABLE"], 2) >> r & 1:
                        add(con["RD_CLK"][r], int(par["RD_CLK_POLARITY"], 2) >> r & 1, con["RD_ADDR"][r * ab:(r + 1) * ab] + con["RD_EN"][r:r + 1])
            elif t in self.post["modules"]:
                for (P, e), ds in self._taken(t).items():
                    for z in pbits(con, P):
                        add(z, e, [y for d in ds for y in pbits(con, d)])
        return res

    def _cklevels(self, a, pn, _seen=None):
        """Levels at which partition a's clock output pn can change, from its clock path only (gates and buffers followed, see _netsup).
        Asynchronous resets do not count, except data inputs with a level of their own and, with exact_resets, all but the design's."""
        memo = self.__dict__.setdefault("_cklmemo", {})
        if (a, pn) in memo:
            return memo[(a, pn)]
        memo[(a, pn)] = set()
        mod = self.mods[a]
        M = self.post["modules"][mod]
        lv = set()
        for x in M["ports"][pn]["bits"]:
            if not isinstance(x, int):
                continue
            for it in self._netsup(mod, self._galias(mod, x)[0], 2):
                if it[0] in ("in", "clk"):
                    dl = it[3] if it[0] == "clk" else 0
                    lv |= {L + dl for L in self._inlevels(a, it[1])}
            for it in self._netsup(mod, self._galias(mod, x)[0], 1) if self.latein or self.exact_resets else ():
                r = self._source(a, it[1])[0] if it[0] in ("rst", "in") else (None,)
                if it[0] == "rst" and r[0] == "pi" and r[4] in self.latein:
                    lv.add(self.latein[r[4]])
                elif self.exact_resets and it[0] in ("in", "clk") and r[0] != "reset":
                    lv |= {L + (it[3] if it[0] == "clk" else 0) for L in self._inlevels(a, it[1])}
        memo[(a, pn)] = lv
        return lv

    def _inlevels(self, a, P):
        """Clock levels of partition a's input port P: -1 for a primary clock, the
        source's levels for a boundary input, 0 for a primary input, none for the reset
        or a constant (a level of their own for late ones, see _late_inputs)."""
        out = set()
        P, i = (P.rsplit("#", 1)[0], int(P.rsplit("#", 1)[1])) if "#" in P else (P, None)
        for r in self.pin[a]:
            if r[1] == P and (i is None or r[2] <= i < r[2] + r[3]):
                if r[0] == "clock":
                    out.add(-1)
                elif r[0] == "bnd":
                    out |= self._cklevels(*r[4])
                elif r[0] == "pi" or r[4] in self.latein:
                    out.add(self.latein.get(r[4], 0))
        return out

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

    def _reads_clock(self, p):
        "Does something in partition p take a primary clock (or logic behind it) as data: a register, a memory, an output?"
        mods, taint = self.post["modules"], self._clock_comb(p)
        M = mods[self.mods[p]]

        def data(t, c):
            if t in mods:
                return set().union(*self._ckdata(t).values())
            return {pn for pn, d in c["port_directions"].items() if d == "input" and pn not in ("CLK", "WR_CLK", "RD_CLK")} if t in SEQ_TYPES else ()
        return any(x in taint for bits in [q["bits"] for q in M["ports"].values() if q["direction"] == "output"]
                   + [c["connections"].get(pn, []) for c in M["cells"].values() for pn in data(c["type"], c)] for x in bits)

    def _skip_fall(self, p, md):
        '''Can partition p skip its falling-edge eval when nothing else changed? Verilator
        runs all input-combinational logic on every eval() (the ico region triggers on
        its first iteration), so a falling-edge eval costs that even when it changes
        nothing. It changes nothing if no logic is falling-edge sensitive or reads a clock as data, no output
        changes at a falling edge, and every edge trigger of the model is a clock port or
        a partition net that does not depend combinationally on a clock (an async reset
        from registers, say): then only the clocks' previous values must be updated.
        md: the directory of its model. Returns the trigger variables of the clock ports, or None if it cannot skip.'''
        if p in self.negedge or any(ch["src"] == p and any(c >= 0 and not e for c, e in ch["spec"]) for ch in self.chans):
            return None
        # derived clocks from other partitions, latches (they open at a falling edge) and
        # phases other than level 0 need every eval
        if self.ckin[p] or self.latchin[p] or self._haslatch(self.mods[p]) or \
                any(p in (ch["src"], ch["dst"]) and ch["phase"][0] != 0 for ch in self.chans) or self._reads_clock(p):
            return None
        mn = self.cls[p]
        ck = {self.pname[(p, r[1])] for r in self.pin[p] if r[0] == "clock"}
        # (Verilator 5.050+ keeps one previous value per region that watches a clock:
        # __Vtrigprevexpr___TOP__clk__0 for ico, __1 for act, ...; all must be updated)
        header = open(os.path.join(md, f"V{mn}___024root.h")).read()
        vars_ = re.findall(r"__Vtrigprevexpr___TOP__((\w+?)__\d+);", header)
        names = {nm for _, nm in vars_}
        # a trigger that is an expression (a clock gate or multiplexer that Verilator put in place of its output)
        exprs = set(re.findall(r"\b(__Vtrigprevexpr_h\w+);", header))
        if exprs:
            code, found, inner = re.compile(r"\b(__Vtrigprevexpr_h\w+)\s*=([^;]*);"), set(), set()
            for f in sorted(os.listdir(md)):
                if f.endswith(".cpp") and "__ALL" not in f:
                    for h, x in code.findall(open(os.path.join(md, f)).read()):
                        found.add(h)
                        inner |= set(re.findall(r"\bvlSelf(?:Ref\.|->)(\w+)", x))
            if found != exprs or inner & ck:
                return None
            names |= inner
        # other input ports: a fall is skipped only when no data input changed, so their
        # previous values (Verilator 5.050+ keeps one per input port for its ico change
        # detection) are still current
        ins = {self.pname.get((p, r[1])) for r in self.pin[p]}
        taint = None
        for nm in sorted(names):
            if nm in ck or nm in ins:
                continue
            m = re.fullmatch(re.escape(mn) + r"__DOT__(n\d+)", nm)
            if not m:
                return None          # a trigger inside a unit: could be a derived clock
            if taint is None:
                taint = self._clock_comb(p)
            if any(isinstance(x, int) and x in taint for x in self.netbits[p].get(m.group(1), [])):
                return None
        return sorted((v, nm) for v, nm in vars_ if nm in ck)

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

    # latch-transparent 1-bit gates: y = clock & latch(enable), latch open while the
    # clock is low (a standard ICG): the output changes only when the clock does
    _AND = ("$and", "$_AND_", "$logic_and")
    _NOT = ("$not", "$_NOT_", "$logic_not")
    _BUF = ("$pos", "$_BUF_")

    def _galias(self, m, x):
        """(root bit, inverted): net bit x of module m follows `root` through buffers,
        inverters, instance ports and latch-based clock gates (a gated clock changes only
        when its clock does, with the same edges: the gate opens and closes only while
        the clock is low). root is x itself when x is driven by anything else."""
        key = (m, x)
        if key in self._amemo:
            return self._amemo[key]
        self._amemo[key] = (x, 0)
        M, drv, inbit = self._modinfo(m)
        r = (x, 0)
        if x in drv:
            cn, opn = drv[x]
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            one = lambda pn: con.get(pn, [None])[0] if len(con.get(pn, [])) == 1 and \
                isinstance(con[pn][0], int) else None  # noqa: E731
            if t in self._NOT and one("A") is not None:
                g = self._galias(m, one("A"))
                r = (g[0], 1 - g[1])
            elif t in self._BUF and one("A") is not None:
                r = self._galias(m, one("A"))
            elif t in self._AND and one("A") is not None and one("B") is not None:
                for a, b in ((one("A"), one("B")), (one("B"), one("A"))):
                    if b not in drv or M["cells"][drv[b][0]]["type"] != "$dlatch":
                        continue
                    lc = M["cells"][drv[b][0]]
                    en = lc["connections"]["EN"]
                    if len(en) != 1 or not isinstance(en[0], int):
                        continue
                    ga, ge = self._galias(m, a), self._galias(m, en[0])
                    pol = int(lc["parameters"]["EN_POLARITY"], 2) & 1
                    # open while root == pol ^ ge_inv; the gate is 0 while root == ga_inv
                    if ga[0] == ge[0] and (pol ^ ge[1]) == ga[1]:
                        r = ga
                        break
            elif t in self.post["modules"]:
                # bit i of the output port (ports may be buses: a struct of clocks)
                bits = self.post["modules"][t]["ports"][opn]["bits"]
                i = con.get(opn, []).index(x) if x in con.get(opn, []) else -1
                if 0 <= i < len(bits) and isinstance(bits[i], int):
                    Ms, _, inb = self._modinfo(t)
                    g = self._galias(t, bits[i])
                    if g[0] in inb:
                        pb = Ms["ports"][inb[g[0]]]["bits"]
                        j = pb.index(g[0])
                        cb = con.get(inb[g[0]], [])
                        if j < len(cb) and isinstance(cb[j], int):
                            h = self._galias(m, cb[j])
                            r = (h[0], h[1] ^ g[1])
        self._amemo[key] = r
        return r

    def _alias(self, m, x):
        """(input port, inverted) if net bit x of module m follows a 1-bit input port
        (see _galias), else None."""
        g = self._galias(m, x)
        M, drv, inbit = self._modinfo(m)
        if g[0] in inbit and len(M["ports"][inbit[g[0]]]["bits"]) == 1:
            return (inbit[g[0]], g[1])
        return None

    # cells whose output never falls when an input rises, nor rises when one falls; and those where it is the other way round
    _UP = ("$and", "$or", "$pos", "$buf", "$logic_and", "$logic_or", "$reduce_and", "$reduce_or", "$reduce_bool", "$_AND_", "$_OR_", "$_BUF_")
    _DOWN = ("$not", "$logic_not", "$_NOT_", "$_NAND_", "$_NOR_")

    def _signs(self, m, x):
        """How net bit x of module m follows the module's input ports: {port: {0: x can rise when the port rises, 1: x can rise
        when the port falls}} (combinational paths only; names as in _netsup). A multiplexer of clocks, or an OR of gated
        ones, has the edges of its inputs: flops behind it change only at rising edges, if those of its inputs do."""
        key, out = ("signs", m, x), {}
        if key in self._amemo:
            r = self._amemo[key]
            return r if r is not None else {it[1]: {0, 1} for it in self._netsup(m, x, 2) if it[0] == "in"}       # (a loop)
        self._amemo[key] = None
        M, drv, inbit = self._modinfo(m)
        g = self._galias(m, x)
        up, down, any_ = [], [], []                          # input bits that x follows, by how it does
        if g[0] != x:                                        # a (gated) copy
            (down if g[1] else up).append(g[0])
        elif x in inbit:
            pb = M["ports"][inbit[x]]["bits"]
            out[f"{inbit[x]}#{pb.index(x)}" if len(pb) > 1 else inbit[x]] = {0}
        elif x in drv:
            cn, opn = drv[x]
            c = M["cells"][cn]
            t, con = c["type"], c["connections"]
            if t in self.post["modules"]:
                v, bits = con.get(opn, []), self.post["modules"][t]["ports"][opn]["bits"]
                i = v.index(x) if x in v else -1
                if 0 <= i < len(bits) and isinstance(bits[i], int):
                    for q, how in self._signs(t, bits[i]).items():
                        y = pbits(con, q)
                        up += y if 0 in how else []
                        down += y if 1 in how else []
            elif t not in self.EDGE and t not in self.ASYNC and t != "$mem_v2":
                k = self._bitkids(m, cn, opn, x)
                if k is None:
                    k = [y for pn, d in c.get("port_directions", {}).items() if d == "input" for y in con[pn]]
                if t == "$mux" or t == "$_MUX_":
                    up, any_ = [y for y in k if y not in con["S"]], con["S"]
                else:
                    (up if t in self._UP else down if t in self._DOWN else any_).extend(k)
        for ys, inv in ((up, 0), (down, 1)):
            for y in ys:
                if isinstance(y, int):
                    for q, how in self._signs(m, y).items():
                        out[q] = out.get(q, set()) | {h ^ inv for h in how}
        for y in any_:
            if isinstance(y, int):
                for it in self._netsup(m, y, 2):
                    if it[0] == "in":
                        out[it[1]] = {0, 1}
        self._amemo[key] = out
        return out

    def _clockitems(self, m, x, pol, dl=1):
        """Support items of something that changes at the edges (polarity pol, None: any)
        of net bit x of module m, dl Verilator iterations after x changes: a flop on x
        (dl = 1), or an instance output that is dl iterations behind its clock port x.
        A clock derived from flops (a divider) gives its flops' outputs a larger dl: they
        update one iteration after their clock does, in the same time step."""
        if not isinstance(x, int):
            return set()            # a constant clock: never changes
        a = self._alias(m, x)
        if a:
            return {("clk", a[0], None if pol is None else pol ^ a[1], dl)}
        out, sign = set(), self._signs(m, x) if pol is not None else {}
        for it in self._netsup(m, self._galias(m, x)[0], 2):
            if it[0] == "in":
                how = sign.get(it[1], ())
                out.add(("clk", it[1], pol ^ min(how) if len(how) == 1 else None, dl))
            else:
                out.add(("clk", it[1], it[2], it[3] + dl))
        return out

    def _clocknet(self, m, x, pol, dl=1):
        """As _clockitems, but as the net of module m that x is a copy of, clock gates included: {("net", its bit, polarity, dl)}. Two
        registers with the same one change together, whatever makes that clock."""
        if not isinstance(x, int):
            return set()
        g, inv = self._galias(m, x)
        return {("net", g, None if pol is None else pol ^ inv, dl)}

    def _netsup(self, m, x, ck=0):
        """Support of net bit x of module m. ck 1: through instances per output bit (exact
        for a clock taken from a bus of clocks), 0: per output port (cheaper for data);
        2: as 1, for a clock's level: a flop's asynchronous reset is not followed (it
        changes a divider's output only while a reset sequence runs); 3: as 2, with the clocks of registers as nets of
        this module (see _clocknet)."""
        prog = self.__dict__.setdefault("_nprog", set())
        if (m, x, ck) in prog:
            return frozenset()      # (a clock that depends on itself: none expected)
        prog.add((m, x, ck))
        try:
            return self._bitsup(m, x, ck)
        finally:
            prog.discard((m, x, ck))

    def _instsup(self, t, con, opn, x, ck=2):
        """Support (over instance type t's input ports) of net bit x, driven by output port
        opn of an instance of t: per bit, since a port may bundle unrelated signals (a
        clock manager's struct of clocks)."""
        v = con.get(opn, [])
        i = v.index(x) if x in v else -1
        bits = self.post["modules"][t]["ports"][opn]["bits"]
        if not 0 <= i < len(bits):
            return {it for it in self._modsup(t, opn) if ck != 2 or it[0] != "rst"}
        return self._bitsof(t, opn, i, ck) if isinstance(bits[i], int) else frozenset()     # (or a constant)

    @of_ports
    def _bitsof(self, m, port, i, ck):
        "Support of bit i of an output port of module m (see _netsup)."
        return self._netsup(m, self.post["modules"][m]["ports"][port]["bits"][i], ck)

    @of_ports
    def _modsup(self, m, port):
        """Support of output `port` of module m, over m's input ports: ("in", P) when it
        depends combinationally on P, ("clk", P, polarity, dl) when it changes at P's
        edges (polarity None: either), dl Verilator iterations later (1: a flop on P).
        Recurses through submodule instances (memoized per port)."""
        key = (m, port)
        if key in self._memo:
            return self._memo[key]
        self._memo[key] = set()          # (combinational loops through ports: none expected)
        M = self.post["modules"][m]
        self._memo[key] = self._trace(m, [x for x in M["ports"][port]["bits"] if isinstance(x, int)])
        return self._memo[key]

    def _trace(self, m, stack, ck=0):
        """Support items of the nets in stack (see _modsup). What reaches them only
        through a flop's asynchronous reset is reset-class: ("rst", port) instead of
        ("in", port), and the clocks of the flops that make a reset are dropped. A reset
        changes outputs only while a reset sequence runs (like the primary reset), so it
        sets no phase and no event for what follows it; its value still crosses partitions.
        (exact_resets: it is followed as any other signal, so that resets in mid-run take
        effect in time, too.)"""
        sup, seen = set(), set()
        stack = [(x, False) for x in stack]
        while stack:
            x, r = stack.pop()
            if (x, r) in seen or (r and (x, False) in seen):
                continue
            seen.add((x, r))
            items, kids = self._edges(m, x, r, ck)
            sup |= items
            stack += kids
        return sup

    def _edges(self, m, x, r, ck):
        """One step of a support trace from net bit x of module m (r: reset-class):
        (support items found here, (net, r) pairs to follow). Per output bit also goes a trace for data (ck 0) through a module
        that stays one in a unit, as if it were flattened."""
        M, drv, inbit = self._modinfo(m)
        if x in inbit:
            pb = M["ports"][inbit[x]]["bits"]
            # a per-bit trace names the bit of a bus input ("port#i"): a struct of clocks
            nm = f"{inbit[x]}#{pb.index(x)}" if ck and len(pb) > 1 else inbit[x]
            return {("rst" if r else "in", nm)}, []
        if x not in drv:
            return set(), []
        cn, opn = drv[x]
        c = M["cells"][cn]
        t, con = c["type"], c["connections"]
        sup, kids = set(), []
        clocked = self._clocknet if ck == 3 else self._clockitems
        if t in self._AND or t in self.post["modules"]:
            g = self._galias(m, x)[0]
            if g != x:                            # a (gated) copy of another net
                return sup, [(g, r)]
        if t in self.post["modules"]:            # submodule instance
            for item in (self._instsup(t, con, opn, x, min(ck or 1, 2)) if ck or m in self.known else self._modsup(t, opn)):
                if item[0] in ("in", "rst"):
                    kids += [(y, r or item[0] == "rst") for y in pbits(con, item[1]) if isinstance(y, int)]
                elif not r:
                    sup |= clocked(m, (pbits(con, item[1]) or [None])[0], item[2], item[3])
            return sup, kids
        if t in self.EDGE or t in self.ASYNC:
            pol = int(c["parameters"]["CLK_POLARITY"], 2) & 1
            if not r:
                sup |= clocked(m, con["CLK"][0], pol)
            for a in (self.ASYNC.get(t, []) if ck < 2 else []):
                kids += [(y, r or not self.exact_resets) for y in con[a] if isinstance(y, int)]
            return sup, kids
        if t == "$mem_v2":
            par = c["parameters"]
            for w in range(int(par["WR_PORTS"], 2)):
                pol = (int(par["WR_CLK_POLARITY"], 2) >> w) & 1
                if not r:
                    sup |= clocked(m, con["WR_CLK"][w], pol)
            nrd = int(par["RD_PORTS"], 2)
            abits = int(par["ABITS"], 2)
            own = con["RD_DATA"].index(x) // int(par["WIDTH"], 2)
            for rd in range(nrd):
                if (int(par["RD_CLK_ENABLE"], 2) >> rd) & 1:
                    pol = (int(par["RD_CLK_POLARITY"], 2) >> rd) & 1
                    if not r:
                        sup |= clocked(m, con["RD_CLK"][rd], pol)
                elif rd == own:                      # a read port depends on its own address only
                    kids += [(y, r) for y in con["RD_ADDR"][rd * abits:(rd + 1) * abits] if isinstance(y, int)]
            return sup, kids
        if t.startswith("$") and any(k in t for k in ("dff", "dlatch", "sr")) and t not in ("$dlatch",):
            sys.exit(f"{m}: unsupported sequential cell {t} ({cn})")
        k = self._bitkids(m, cn, opn, x)                     # combinational (and latches)
        if k is None:
            k = [y for pn, d in c.get("port_directions", {}).items() if d == "input" for y in con[pn]]
        kids += [(y, r) for y in k if isinstance(y, int)]
        return sup, kids

    def _bitkids(self, m, cn, opn, x):
        """The input bits that bit x of output opn of combinational cell cn depends on, for cells whose output
        bits do not all depend on every input bit; None for the others. Without it, a word-wide mux ties all bits
        of a bus together: signals that share the bus look like same-cycle loops between partitions."""
        c = self._modinfo(m)[0]["cells"][cn]
        t, con, par = c["type"], c["connections"], c.get("parameters", {})
        bitwise = t in ("$and", "$or", "$xor", "$xnor", "$not", "$pos", "$buf")
        if not (bitwise or t in ("$add", "$sub", "$neg", "$mux", "$pmux", "$bwmux", "$dlatch")):
            return None
        index = self._minfo.setdefault("~index", {}).setdefault((m, cn, opn), {})   # output bit -> position
        if not index:
            index.update((b, i) for i, b in enumerate(con[opn]))
        i = index[x]

        def bit(pn):                                         # bit i of an operand, sign-extended if signed
            v = con.get(pn, [])
            return v[i:i + 1] or (v[-1:] if int(par.get(pn + "_SIGNED", "0"), 2) else [])
        if bitwise:
            return bit("A") + bit("B")
        if t in ("$add", "$sub", "$neg"):                    # carries only go up
            return con["A"][:i + 1] + con.get("B", [])[:i + 1] + bit("A") + bit("B")
        if t == "$mux":
            return [con["A"][i], con["B"][i]] + con["S"]
        if t == "$bwmux":
            return [con["A"][i], con["B"][i], con["S"][i]]
        if t == "$pmux":
            return [con["A"][i]] + con["B"][i::len(con[opn])] + con["S"]
        return [con["D"][i]] + con["EN"]                     # $dlatch

    def _bitsup(self, m, x0, ck):
        """Support of net bit x0 of module m (as _trace(m, [x0], ck)), memoized per net
        and reset class, so that the support of every bit of a wide bus costs one walk of
        their joint fan-in cone. Nets on a loop (through latches) share their loop's
        support (Tarjan's strongly connected components)."""
        memo = self._nmemo
        K = lambda n: ("b", m, n[0], n[1], ck)  # noqa: E731
        root = (x0, False)
        if K(root) in memo:
            return memo[K(root)]
        index, low, onst, st = {}, {}, set(), []
        loc, kidsof = {}, {}
        work = [(root, 0)]
        while work:
            n, i = work.pop()
            if i == 0:
                if K(n) in memo or n in index:
                    continue
                index[n] = low[n] = len(index)
                st.append(n)
                onst.add(n)
                loc[n], kidsof[n] = self._edges(m, n[0], n[1], ck)
            kids = kidsof[n]
            while i < len(kids):
                c = kids[i]
                i += 1
                if K(c) in memo:
                    continue
                if c not in index:
                    work.append((n, i))
                    work.append((c, 0))
                    break
                if c in onst:
                    low[n] = min(low[n], index[c])
            else:
                if low[n] == index[n]:         # n roots a component: pop it, finish it
                    comp = []
                    while True:
                        y = st.pop()
                        onst.discard(y)
                        comp.append(y)
                        if y == n:
                            break
                    cs = set(comp)
                    parts = [loc[y] for y in comp if loc[y]]
                    parts += [memo[K(c)] for y in comp for c in kidsof[y] if c not in cs]
                    big = max(parts, key=len, default=frozenset())
                    u = frozenset().union(*parts) if parts else frozenset()
                    if len(u) == len(big) and isinstance(big, frozenset):
                        u = big                  # share the object (most nets copy one input's set)
                    for y in comp:
                        memo[K(y)] = u
                        del kidsof[y], loc[y]
                if work:                        # the parent continues; it takes n's low link
                    p = work[-1][0]
                    if p in low and n in low and K(n) not in memo:
                        low[p] = min(low[p], low[n])
        return memo[K(root)]

    @of_ports
    def _ckbits(self, m):
        """Bits of module m's input ports (named as in _netsup) that clock something in it, directly or through derived clocks:
        {bit: (min dl, max dl, {1: at rising edges, 0: at falling ones, None: at either})}, dl as in _modsup."""
        if ("bits", m) in self._ckmemo:
            return self._ckmemo[("bits", m)]
        self._ckmemo[("bits", m)] = {}
        M, res, seen = self.post["modules"][m], {}, set()

        def add(x, pol, dl=1):
            if (x, pol, dl) in seen:
                return
            seen.add((x, pol, dl))
            for it in self._clockitems(m, x, pol, dl):
                lo, hi, pols = res.get(it[1], (it[3], it[3], frozenset()))
                res[it[1]] = (min(lo, it[3]), max(hi, it[3]), pols | {it[2]})
        for c in M["cells"].values():
            t, con = c["type"], c["connections"]
            if t in self.EDGE or t in self.ASYNC:
                add(con["CLK"][0], int(c["parameters"]["CLK_POLARITY"], 2) & 1)
            elif t == "$mem_v2":
                par = c["parameters"]
                for w in range(int(par["WR_PORTS"], 2)):
                    add(con["WR_CLK"][w], (int(par["WR_CLK_POLARITY"], 2) >> w) & 1)
                for r in range(int(par["RD_PORTS"], 2)):
                    if (int(par["RD_CLK_ENABLE"], 2) >> r) & 1:
                        add(con["RD_CLK"][r], (int(par["RD_CLK_POLARITY"], 2) >> r) & 1)
            elif t in self.post["modules"]:
                for q, (lo, hi, pols) in self._ckbits(t).items():
                    for x in pbits(con, q):
                        for pol in pols:
                            add(x, pol, lo)
                            add(x, pol, hi)
        self._ckmemo[("bits", m)] = res
        return res

    @of_ports
    def _ckports(self, m):
        """Input ports of module m that clock something in it: {port: (min dl, max dl)} over its bits (see _ckbits)."""
        if m not in self._ckmemo:
            res = {}
            for q, (lo, hi, _) in self._ckbits(m).items():
                a = res.get(pname(q), (lo, hi))
                res[pname(q)] = (min(a[0], lo), max(a[1], hi))
            self._ckmemo[m] = res
        return self._ckmemo[m]

    @of_ports
    def _ckdata(self, m):
        """Input ports of module m sampled at the edges of each of its clock inputs:
        {clock (a 1-bit port, or "port#i" of a bus): {data input port}}. A flop's data
        and enable pins, a memory's write pins and clocked read address, and through
        submodule instances. The clock of a flop on a derived clock is the input port(s)
        it derives from. A flop's asynchronous pins count too: whether it updates at an
        edge depends on them (a reset synchronizer releasing on a reset from elsewhere)."""
        if m in self._cdmemo:
            return self._cdmemo[m]
        self._cdmemo[m] = {}
        M = self.post["modules"][m]
        res = collections.defaultdict(set)

        names = {}                               # support (many nets share one) -> the ports in it

        def ins(bits):
            out = set()
            for s in {id(s): s for y in bits if isinstance(y, int) for s in [self._netsup(m, y, 0)]}.values():
                if id(s) not in names:
                    names[id(s)] = s, {pname(it[1]) for it in s if it[0] == "in"}
                out |= names[id(s)][1]
            return out

        def add(ckitems, bits):
            d = ins(bits)
            for it in ckitems:
                res[it[1]] |= d
        for cn, c in M["cells"].items():
            t, con = c["type"], c["connections"]
            if t in self.EDGE or t in self.ASYNC:
                sk = {"CLK"}
                add(self._clockitems(m, con["CLK"][0], None),
                    [y for pn, d in c.get("port_directions", {}).items() if d == "input" and pn not in sk
                     for y in con[pn]])
            elif t in ("$dlatch", "$adlatch"):
                add(self._clockitems(m, con["EN"][0], None), con["D"])
            elif t == "$mem_v2":
                par = c["parameters"]
                nw, nr = int(par["WR_PORTS"], 2), int(par["RD_PORTS"], 2)
                ab, wd = int(par["ABITS"], 2), int(par["WIDTH"], 2)
                for w in range(nw):
                    add(self._clockitems(m, con["WR_CLK"][w], None),
                        con["WR_ADDR"][w * ab:(w + 1) * ab] + con["WR_DATA"][w * wd:(w + 1) * wd] +
                        con["WR_EN"][w * wd:(w + 1) * wd])
                for r in range(nr):
                    if (int(par["RD_CLK_ENABLE"], 2) >> r) & 1:
                        add(self._clockitems(m, con["RD_CLK"][r], None),
                            con["RD_ADDR"][r * ab:(r + 1) * ab] + con.get("RD_EN", [])[r:r + 1] +
                            con.get("RD_SRST", [])[r:r + 1])
            elif t in self.post["modules"]:
                sp = self.post["modules"][t]["ports"]
                for q, ds in self._ckdata(t).items():
                    qn = pname(q)
                    cb = con.get(qn) or []
                    i = int(q.split("#")[1]) if "#" in q else 0
                    b = cb[i] if i < len(cb) else None
                    lo, hi = self._ckports(t).get(qn, (1, 1))
                    add(self._clockitems(m, b, None, lo) | self._clockitems(m, b, None, hi),
                        [y for dp in ds if dp in sp for y in con.get(dp, [])])
            elif t in SEQ_TYPES:
                # anything else sequential: every input is sampled by every clock-like pin
                add(set().union(*[self._clockitems(m, y, None) for pn, v in con.items()
                                  for y in v[:1]]) if con else set(),
                    [y for v in con.values() for y in v])
        self._cdmemo[m] = dict(res)
        return self._cdmemo[m]

    @of_ports
    def _latches(self, m):
        """The latches in module m and below, put together by what opens them: {items of _clockitems for the edges that do (dl 0: an
        input port at once, more: through registers): the support of their data, as _netsup with ck = 2}. Without those that
        nobody reads while they are closed, and without data from registers which the edge that closes the latch triggers itself:
        whenever these change, the latch has closed one level before, and if its enable changes again in this moment, it
        opens. (self._lmemo[("shut", m)]: {items: these edges, as _clocknet gives them; None: not known}.)"""
        if ("latches", m) in self._lmemo:
            return self._lmemo[("latches", m)]
        res = self._lmemo[("latches", m)] = {}
        shuts = self._lmemo[("shut", m)] = collections.defaultdict(set)
        for cn, c in self.post["modules"][m]["cells"].items():
            t, con = c["type"], c["connections"]
            if t == "$dlatch":
                if self._unread(m, cn):
                    continue
                pol = int(c["parameters"]["EN_POLARITY"], 2) & 1
                E, shut = frozenset(self._clockitems(m, con["EN"][0], pol, 0)), self._clocknet(m, con["EN"][0], 1 ^ pol)
                res.setdefault(E, set()).update(*(self._latchdata(m, x, shut) for x in con["D"]))
                shuts[E] |= shut
            elif t in self.post["modules"]:
                def net(it):
                    return (pbits(con, it[1]) or [None])[0]
                for E, D in self._latches(t).items():
                    e = frozenset().union(*(self._clockitems(m, net(it), it[2], it[3]) for it in E))
                    d = res.setdefault(e, set())
                    one = next(iter(E)) if len(E) == 1 else (0, 0, None, 0)       # (else the enable is no copy of one net out here)
                    shut = self._clocknet(m, net(one), 1 ^ one[2]) if one[2] is not None and one[3] == 0 else set()
                    shuts[e] |= shut or {None}
                    for it in D:
                        if it[0] == "clk":
                            if not (shut and self._clocknet(m, net(it), it[2], it[3]) == shut):
                                d |= self._clockitems(m, net(it), it[2], it[3])
                        elif it[0] == "in":
                            d.update(*(self._latchdata(m, x, shut) for x in pbits(con, it[1])))
        return res

    def _latchdata(self, m, x, shut):
        "Support of net bit x of module m, without the registers that the edge `shut` triggers (as _clocknet gives it)."
        out = set()
        for it in self._netsup(m, x, 3) if isinstance(x, int) else ():
            if it[0] != "net":
                out.add(it)
            elif it not in shut:
                out |= self._clockitems(m, *it[1:])
        return out

    @of_ports
    def _asyncports(self, m):
        """Input ports of module m that reach an asynchronous input of a flop (a reset) combinationally or through the
        flops that make it."""
        key = ("async", m)
        if key not in self._lmemo:
            self._lmemo[key] = set()
            res = set()
            for c in self.post["modules"][m]["cells"].values():
                t, con = c["type"], c["connections"]
                if t in self.known and m in self.known:      # (a module that stays one in a unit: as if it were flattened)
                    pins = [con.get(q, [])[i:i + 1] for q, ix in self._asyncbits(t).items() for i in ix]
                else:
                    pins = [con.get(q, []) for q in self.ASYNC.get(t) or (self._asyncports(t) if t in self.post["modules"] else ())]
                for x in {x for v in pins for x in v if isinstance(x, int)}:
                    res |= {pname(it[1]) for it in self._netsup(m, x) if it[0] in ("in", "rst")}
            self._lmemo[key] = res
        return self._lmemo[key]

    @of_ports
    def _asyncbits(self, m):
        "The bits of the ports of _asyncports that do so: {port: positions}."
        out = collections.defaultdict(set)
        for c in self.post["modules"][m]["cells"].values():
            t, con = c["type"], c["connections"]
            pins = {q: None for q in self.ASYNC.get(t, ())} if t not in self.post["modules"] else self._asyncbits(t) if self._asyncports(t) else {}
            for x in {x for q, ix in pins.items() for i, x in enumerate(con.get(q, ())) if isinstance(x, int) and (ix is None or i in ix)}:
                for it in self._netsup(m, x, 1):
                    if it[0] in ("in", "rst"):
                        out[pname(it[1])].add(int(it[1].rsplit("#", 1)[1]) if "#" in it[1] else 0)
        return dict(out)

    def _haslatch(self, m):
        return bool(self._latches(m))

    def _unread(self, m, latch):
        """Whether nothing looks at this latch of module m while it is closed: then it does not matter what it keeps, and it is
        combinational logic. Synthesis makes such latches of variables that a block sets only on the paths on which it uses
        them. Selects are compared as decision diagrams, in which anything but simple logic counts as unknown."""
        M, drv, _ = self._modinfo(m)
        cells, B, val = M["cells"], Bdd(), {}
        if ("readers", m) not in self._lmemo:
            rd = collections.defaultdict(list)
            for cn, c in cells.items():
                for pn, xs in c["connections"].items():
                    for i, x in enumerate(xs):
                        if isinstance(x, int) and drv.get(x) != (cn, pn):
                            rd[x].append((cn, pn, i))
            self._lmemo[("readers", m)] = rd, {x for q in M["ports"].values() if q["direction"] != "input" for x in q["bits"]}
        rd, leaves = self._lmemo[("readers", m)]
        inv = lambda f: B.ite(f, 0, 1)  # noqa: E731

        def some(xs):
            f = 0
            for x in xs[::-1]:
                f = B.ite(bit(x), 1, f)
            return f

        def bit(x):
            "Net bit x as a function of the unknown ones"
            if x in ("0", "1"):
                return int(x)
            x = x if isinstance(x, int) else (x, len(val))          # (undefined: anything, every time)
            if x in val:
                return val[x]
            val[x] = B.make(len(val), 0, 1)               # (what it stays if it is unknown, or meets itself in a loop)
            cn = drv.get(x, (None, None))[0]
            if cn is None or "Y" not in cells[cn]["connections"]:
                return val[x]
            t, q = cells[cn]["type"], cells[cn]["connections"]
            i, a, b = q["Y"].index(x), q.get("A", []), q.get("B", [])
            f = None
            if t == "$mux":
                f = B.ite(bit(q["S"][0]), bit(b[i]), bit(a[i]))
            elif t == "$not" and i < len(a):
                f = inv(bit(a[i]))
            elif t in ("$and", "$or", "$xor", "$xnor") and i < min(len(a), len(b)):
                f, g = bit(a[i]), bit(b[i])
                f = {"$and": (g, 0), "$or": (1, g), "$xor": (inv(g), g), "$xnor": (g, inv(g))}[t]
                f = B.ite(bit(a[i]), *f)
            elif i == 0 and t in ("$reduce_or", "$reduce_bool", "$logic_not"):
                f = some(a) if t != "$logic_not" else inv(some(a))
            elif i == 0 and t in ("$logic_and", "$logic_or"):
                f = B.ite(some(a), *((some(b), 0) if t == "$logic_and" else (1, some(b))))
            elif i == 0 and (t == "$reduce_and" or t in ("$eq", "$ne") and len(a) == len(b)):
                f = 1
                for u, v in zip(a, b or ["1"] * len(a)):
                    g = bit(v)
                    f = B.ite(B.ite(bit(u), g, inv(g)), f, 0)
                f = inv(f) if t == "$ne" else f
            val[x] = val[x] if f is None else f
            return val[x]

        def seen(x, when):
            "Whether bit x may be looked at under this condition"
            if (x, when) in been:
                return False
            been.add((x, when))
            if len(been) > 20000:
                raise OverflowError("too many readers")
            for cn, pn, i in rd[x]:
                t, q = cells[cn]["type"], cells[cn]["connections"]
                o = q.get("B" if pn == "A" else "A", [])
                if cn == latch and pn == "D":
                    continue
                if t == "$mux" and pn != "S":
                    g = bit(q["S"][0]) if pn == "B" else inv(bit(q["S"][0]))
                elif t in ("$and", "$or") and i < min(len(o), len(q["Y"])):
                    g = bit(o[i]) if t == "$and" else inv(bit(o[i]))
                else:
                    return True
                g = B.ite(when, g, 0)
                if g and seen(q["Y"][i], g):
                    return True
            return x in leaves
        c, been = cells[latch], set()
        try:
            shut = bit(c["connections"]["EN"][0])
            shut = inv(shut) if int(c["parameters"]["EN_POLARITY"], 2) & 1 else shut
            return not any(seen(x, shut) for x in c["connections"]["Q"] if isinstance(x, int))
        except (OverflowError, RecursionError):
            return False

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
        pb = self.post["modules"][self.mods[p]]["ports"][port]["bits"]
        # per bit, through instances too (a unit's response struct holds both registered
        # and combinational bits); memoized per net, so a wide port costs one cone walk
        pb = [x for x in pb if isinstance(x, int)]
        sup = set().union(*[self._netsup(self.mods[p], x, 1) for x in pb])
        # (exact_resets: registers keep their values when the reset ends, which can be after all clock events of a time step, see
        # _late_inputs. Only what follows it some other way changes then)
        now = set().union(*[self._netsup(self.mods[p], x, 2) for x in pb]) if self.exact_resets and self.reset else sup
        for item in sup:
            kept = item not in now
            bits = [x for x in pbits(inst["connections"], item[1]) if isinstance(x, int)]
            item = (item[0], pname(item[1])) + tuple(item[2:])
            if item[0] == "clk":
                if not bits:
                    continue                          # constant clock
                nm = topin.get(bits[0])
                if nm in self.clocks:
                    out.add(("clk", nm, item[2], item[3]))
                elif nm is None:
                    out.add(("ckbnd", item[1], item[3]))      # a clock from another partition
                elif self.reset and nm == self.reset[0]:
                    out.add(("ckreset", item[3]))
                else:
                    out.add(("ckpi", nm, item[3]))
                continue
            if item[0] == "rst":                      # through an asynchronous reset
                for x in bits:
                    nm = topin.get(x)
                    if nm is None:
                        out.add(("rstbnd", item[1]))
                    elif self.reset and nm == self.reset[0]:
                        out.add(("reset",))
                    elif nm not in self.clocks:
                        out.add(("pi", nm))
                continue
            for x in bits:
                nm = topin.get(x)
                if nm is None:
                    out.add(("bnd", item[1]))
                elif nm in self.clocks:
                    out.add(("clockdata", nm))
                elif self.reset and nm == self.reset[0]:
                    out.add(("reset",) if kept else ("rstdata", nm))
                else:
                    out.add(("pi", nm))
        return out

    def _write_verilog(self):
        """One Verilog file per partition that is simulated, ports renamed to plain identifiers."""
        mods = {p: mn for p, mn in self.mods.items() if p not in self.played}
        pm = set(mods.values())
        # (the partitions with cells of their own; the lists of bits stay those of self.post)
        post = {"modules": {mn: {**m, "cells": {cn: dict(c) for cn, c in m["cells"].items()}} for mn, m in self.post["modules"].items() if mn in pm}}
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
        self.nunits = units
        # canonical names (ports bp<i>, wires n<i>, cells c<i>) so that structurally
        # identical partitions produce identical Verilog and share one compiled model
        self.pname, self.netbits, self.nets = {(p, pn): f"bp{i}" for p in self.played for i, pn in enumerate(self.post["modules"][self.mods[p]]["ports"])}, {}, {}
        # (In a split of dies the units have the first numbers: the same parts of two equal dies are the same text then, although
        # logic that is left out has numbers too, and not the same ones.)
        num = {}
        for mn in self.mods.values():
            cells = self.post["modules"][mn]["cells"]
            first = [cn for cn, c in cells.items() if c["type"] in self.post["modules"]] if self.whole or self.records else []
            num[mn] = {cn: i for i, cn in enumerate(dict.fromkeys([*first, *cells]))}
        # the instance behind each cell c<i> of the partitions' Verilog
        self.cells = {p: {i: cn for cn, i in num[mn].items() if self.post["modules"][mn]["cells"][cn]["type"] in self.post["modules"]} for p, mn in self.mods.items()}
        for p, mn in mods.items():
            m = post["modules"][mn]
            order = list(m["ports"])
            pren = {pn: f"bp{i}" for i, pn in enumerate(order)}
            for pn in order:
                self.pname[(p, pn)] = pren[pn]
            nn = {}
            self.nets[p] = {i: nm for i, nm in enumerate(m["netnames"]) if nm not in pren}
            start = {x: b for c in m["cells"].values() for x, b in zip(c["connections"].get("Q", ()), reversed(c.get("attributes", {}).get("start", "")))}
            names, own = m["netnames"], {}
            if start:                            # only the wire that becomes the register has its value: see name() in rtlil.py
                names = {**names, **{pn: m["ports"][pn] for pn in order if pn not in names}}
                for nm, v in [(pn, m["ports"][pn]) for pn in order] + [*reversed(names.items())]:
                    for x in v["bits"]:
                        own.setdefault(x, nm)
            for i, (nm, v) in enumerate(names.items()):
                init = "".join(start.get(x, "x") if own[x] == nm else "x" for x in reversed(v["bits"])) if start else ""
                nn[pren.get(nm, f"n{i}")] = {"bits": v["bits"], "hide_name": 0, "attributes": {"init": init} if init.strip("x") else {}}
            self.netbits[p] = {k: v["bits"] for k, v in nn.items()}
            m["netnames"] = nn
            m["ports"] = {pren[pn]: m["ports"][pn] for pn in order}
            m["cells"] = {f"c{num[mn][cn]}": c for cn, c in m["cells"].items()}
            for c in m["cells"].values():
                c["attributes"] = {}
            m["attributes"] = {}
        self.width = {(p, pn): len(self.post["modules"][mn]["ports"][pn]["bits"])
                      for p, mn in self.mods.items() for pn in self.post["modules"][mn]["ports"]}
        for (p, v), pn in self.early.items():    # (the same member of the model)
            self.pname[(p, v)], self.width[(p, v)] = self.pname[(p, pn)], self.width[(p, pn)]
        rj = os.path.join(self.dir, "parts.il")
        rtlil.dump(post, rj)
        tmp = {p: os.path.join(self.dir, f"{mn}.v") for p, mn in mods.items()}
        ys = os.path.join(self.dir, "write.ys")
        L = [f"read_rtlil {rj}", *rtlil.contents(post)]
        for p, mn in mods.items():
            L += [f"select {mn}", f"write_verilog -noattr -selected {tmp[p]}", "select -clear"]
        open(ys, "w").write("\n".join(L) + "\n")
        sh(["yosys", "-q", "-s", ys])
        groups, self.cls, self.vfiles = {}, dict.fromkeys(self.played), {}
        for p, mn in sorted(mods.items()):
            text = re.sub(r"^/\*.*?\*/\s*", "", open(tmp[p]).read(), flags=re.S).replace(mn, "@M@")
            if text not in groups:
                groups[text] = mn
                self.vfiles[mn] = tmp[p]
            self.cls[p] = groups[text]
        self.nclasses = len(groups)
        self.negedge = {p for p in mods if self._falling(p)}

    def _falling(self, p):
        """Can something in partition p sample when a primary clock falls? Data inputs change right after that edge, so they
        must not join its eval. (Clocks derived from registers in other partitions have phases of their own.)"""
        ck, own = self._ckbits(self.mods[p]), {r[1] for r in self.pin[p] if r[0] == "clock"}
        early = {r[1] for r in self.pin[p] if r[0] == "bnd" and self.port_phase[tuple(r[4])][0] < 0}
        return any(pname(q) in own and pols != {1} or pname(q) in early for q, (_, _, pols) in ck.items())

    # -----------------------------------------------------------------------------------
    def describe(self):
        top = self.post["modules"]
        L = [f"{self.design}: {self.k} partition(s) ({self.nclasses} distinct), {self.mode} mode"
             + (f", {self.nunits} unit instance(s) compiled from source" if self.mode == "rtl" else "")]
        L += [f"  note: {n}" for n in self.notes[:8]]
        for p, mn in self.mods.items():
            if p in self.played:
                L.append(f"  p{p}: played, partition {self.played[p]} of {os.path.basename(self.play['from'])}")
                continue
            m = top[mn]
            ncell = sum(1 for c in m["cells"].values() if c["type"] not in top)
            nunit = sum(1 for c in m["cells"].values() if c["type"] in top)
            nin = sum(1 for r in self.pin[p] if r[0] == "bnd")
            L.append(f"  p{p}: {nunit} units + {ncell} glue cells, clocks "
                     f"{sorted({r[4] for r in self.pin[p] if r[0] == 'clock'})}, boundary input runs {nin}")
        for ch in self.chans:
            spec = ", ".join("reset" if c < 0 else f"{self.clocks[c]}{'↑' if e else '↓'}"
                             for c, e in ch["spec"]) or "constant"
            L.append(f"  p{ch['src']} -> p{ch['dst']}: {sum(w for _, w in ch['layout'].values())} bits in {len(ch['ports'])} port(s); "
                     f"changes on {spec}" + (f" at phase {ch['phase']}" if ch["phase"] != (0, 0) else "")
                     + (f"; combinational from p{', p'.join(str(self.chans[d]['src']) for d in ch['deps'])}"
                        if ch["deps"] else "")
                     + (f"; clocked by p{', p'.join(str(self.chans[d]['src']) for d in ch['ckdeps'])}"
                        if ch["ckdeps"] else ""))
        for p in range(self.k):
            if self.ckin.get(p):
                L.append(f"  p{p}: clocked by inputs from " + ", ".join(
                    f"p{self.chans[ci]['src']} ({','.join(self.chans[ci]['ports'][:2])}, level {self.chans[ci]['phase'][0]})"
                    for ci in sorted(self.ckin[p])))
            if self.ckcascade.get(p):
                L.append(f"  p{p}: clocks derived inside the partition, {self.ckcascade[p]} level(s) deep")
            if p in self.openlatch:
                L.append(f"  p{p}: settled before every clock edge, for latches that can be open when their data changes "
                         f"({'; '.join(self.openlatch[p][1][:2])})")
            if p in self.pinck:
                L.append(f"  p{p}: {', '.join(sorted(self.pinck[p]))} can make clock edges: applied in an eval of their own, right after the clocks have fallen")
        if self.comb_through:
            L.append(f"  COMBINATIONAL CYCLE BETWEEN PARTITIONS: {len(self.comb_through)} "
                     f"(e.g. {self.comb_through[0][2][1]}); not runnable conservatively")
        return "\n".join(L)

    # -----------------------------------------------------------------------------------
    def runtime(self):
        """C++ runtime: one resumable stepper per partition, threads round-robin over them."""
        K = len(self.clocks)
        k = self.k
        L = list(HEADERS)
        for mn in dict.fromkeys(x for x in self.cls.values() if x):
            L.append(f'#include "V{mn}.h"')
            L.append(f'#include "V{mn}___024root.h"')
            if mn in getattr(self, "gated", ()):
                L.append(f'void V{mn}___024root___ng_dump(V{mn}___024root*, FILE*); bool V{mn}___024root___ng_owes(const V{mn}___024root*, uint32_t);')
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
            '// n bits of a port (of W bits) from bit lo, all known at compile time',
            '// the ports in the struct of a model (Verilator 5.050 and later: in a struct of their own, unless the change gate has laid it out)',
            'template <class T> static inline auto& ports(T& r) { if constexpr (requires { r.__VprimaryPorts; }) return r.__VprimaryPorts; else return r; }',
            'template <unsigned lo, unsigned n, unsigned W, class T> static inline void wrc(T& v, uint64_t x) {',
            '  if constexpr (lo == 0 && n == W && W <= 64) v = (T)x; else wr(v, lo, n, x); }',
            'template <unsigned lo, unsigned n, class T> static inline uint64_t rdc(const T& v) { return ((uint64_t)v >> lo) & msk(n); }',
            'template <unsigned lo, unsigned n, std::size_t N> static inline uint64_t rdc(const VlWide<N>& v) {',
            '  constexpr unsigned k = lo >> 5, s = lo & 31; uint64_t r = (uint64_t)v[k] >> s;',
            '  if constexpr (n > 32 - s) r |= (uint64_t)v[k + 1] << (32 - s);',
            '  if constexpr (n > 64 - s) r |= (uint64_t)v[k + 2] << (64 - s);',
            '  return r & msk(n); }',
            'static inline uint64_t get(const uint64_t* w, unsigned off, unsigned n) {',
            '  uint64_t r = w[off >> 6] >> (off & 63);',
            '  if ((off & 63) + n > 64) r |= w[(off >> 6) + 1] << (64 - (off & 63));',
            '  return r & msk(n); }',
            'static inline void put(uint64_t* w, unsigned off, unsigned n, uint64_t x) {',
            '  x &= msk(n); unsigned s = off & 63;',
            '  w[off >> 6] = (w[off >> 6] & ~(msk(n) << s)) | (x << s);',
            '  if (s + n > 64) { unsigned h = s + n - 64; w[(off >> 6) + 1] = (w[(off >> 6) + 1] & ~msk(h)) | (x >> (64 - s)); } }',
            f'constexpr int K = {K};',
            f'static uint64_t NR = {1024 if getattr(self, "la_decl", None) or os.environ.get("HDLPDES_OPT") else 64};   // least slots per channel (power of 2; HDLPDES_RING)',
            'static int64_t r[K], rst0, rstT, T; static uint64_t cycles;',
            '// A thread that has to wait spins, which needs a CPU for every thread. With fewer CPUs it would spin away the time of',
            '// the threads that have work: then it gives its CPU away instead. That is for checks, such a run says nothing about',
            '// speed ("crowded" in the last line of the output). HDLPDES_CPUS=N: other runs go on beside this one, N CPUs are left',
            'static int ncpu = 0; static bool crowded = false;',
            'static void willSpin(int n) {',
            '  cpu_set_t s; ncpu = sched_getaffinity(0, sizeof s, &s) ? 1 << 20 : CPU_COUNT(&s);',
            '  if (const char* e = getenv("HDLPDES_CPUS")) ncpu = std::min(ncpu, atoi(e));',
            '  crowded = n > ncpu; }',
            'static inline void spin() { if (crowded) sched_yield(); else _mm_pause(); }',
            '// next time > t at which clock c has a rising (e=1) / falling (e=0, includes t=0) edge',
            'static inline int64_t nextEdge(int64_t t, int c, int e) {',
            '  int64_t m = t < 0 ? 0 : t / r[c] + 1; if ((m & 1) != e) m++; return m * r[c]; }',
            'static inline bool isEdge(int64_t t, int c, int e) { return t % r[c] == 0 && ((t / r[c]) & 1) == e; }',
            '// reset is applied at t = 0 and released at the falling edge of primary cycle rst0',
            'static inline bool isRst(int64_t t) { return t == 0 || t == rstT; }',
            'static inline int64_t nextRst(int64_t t) { return t < 0 ? 0 : t < rstT ? rstT : INT64_MAX; }',
            '// the edges at every time, so that the steppers need no divisions: bit 2c = clock c rises, 2c + 1 = it falls.',
            '// A table over the hyperperiod LP of the clocks (LP = 0: too long for a table, computed at every step)',
            'static std::vector<uint64_t> evt; static uint32_t LP = 0;',
            'static inline uint64_t evOf(int64_t t) { uint64_t e = 0;',
            '  for (int c = 0; c < K; c++) if (t % r[c] == 0) e |= 1ull << (2 * c + !((t / r[c]) & 1)); return e; }',
            'static inline int64_t dv(int64_t t, int c) { return r[c] == 1 ? t : t / r[c]; }',
            f'static std::vector<uint32_t> nd[{max(1, len(self.chans))}];   // per channel: time to its next change',
            'static void evInit(const uint64_t* mask) {',
            '  int64_t l = 1; for (int c = 0; c < K; c++) { const int64_t x = 2 * r[c]; l = l / std::gcd(l, x) * x; if (l > 4096) return; }',
            '  LP = (uint32_t)l; evt.resize(l); for (int64_t t = 0; t < l; t++) evt[t] = evOf(t);',
            f'  for (int ci = 0; ci < {len(self.chans)}; ci++) {{ nd[ci].assign(l, 0); if (!mask[ci]) continue;',
            '    for (int64_t t = 0; t < l; t++) { uint32_t d = 1; while (!(evt[(t + d) % l] & mask[ci])) d++; nd[ci][t] = d; } } }',
            'struct alignas(64) Chan {',
            '  alignas(64) std::atomic<uint64_t> prod{0};   // messages published (read by the producer side only)',
            '  alignas(64) std::atomic<uint64_t> cons{0};   // messages taken (written by the receiver, read by the producer when the ring looks full)',
            '  // nr slots of whole cache lines, {number of the message + 1 | c, h, changed, words[nw]}: a receiver looks at the',
            '  // number of the slot it expects next, so a short message costs one cache miss',
            '  alignas(64) uint64_t nr = 64; uint64_t st = 8; uint64_t* buf = nullptr; int nw = 1;   // (never written while the design runs)',
            '  std::vector<uint64_t> first;   // the values before the first clock edge, see startValues()',
            '  void init(int n, uint64_t slots) { nw = n; nr = slots; st = (4 + n + 7) / 8 * 8; buf = (uint64_t*)aligned_alloc(64, nr * st * 8); memset(buf, 0, nr * st * 8); first.assign(n + 1, 0); }',
            '  uint64_t* slot(uint64_t i) const { return buf + (i & (nr - 1)) * st + 1; }',
            '  bool has(uint64_t i) const { return __atomic_load_n(slot(i) - 1, __ATOMIC_ACQUIRE) == i + 1; }',
            '  void pub(uint64_t i) { __atomic_store_n(slot(i) - 1, i + 1, __ATOMIC_RELEASE); prod.store(i + 1, std::memory_order_release); }',
            '};',
            f'static Chan chan[{max(1, len(self.chans))}];',
            '// slots for a channel with messages at the clock edges ch, for a partition that only looks at its inputs at the edges st:',
            '// what it gets in between should fit in twice, or its sender has to stop and wait (at most 4096: see Stepper::drain)',
            'static uint64_t room(uint64_t ch, uint64_t st) {',
            '  double gap = 0, rate = 0; uint64_t n = NR;',
            '  for (int b = 0; b < 2 * K; b++) { if (st >> b & 1) gap = gap ? std::min(gap, 2.0 * r[b / 2]) : 2.0 * r[b / 2]; if (ch >> b & 1) rate += 1 / (2.0 * r[b / 2]); }',
            '  while (n < 2 * gap * rate + 8 && n < 4096) n *= 2;',
            '  return n; }',
            'static bool dump = false;',
            '// HDLPDES_SUM=1: a checksum of everything that a partition publishes, and when, at the end of the output. A run that',
            '// records the outputs settles everything before every rising edge; the others have to publish the same without that',
            'static bool sums = false;',
            '// HDLPDES_PROF=1: TSC cycles and counts of eval() per partition (0 rising edge, 1 comb phase, 2 inputs, 3 falling edge)',
            'static bool prof = false;',
            '// HDLPDES_CKPT_TEST=N: every N cycles each partition saves its model state, runs three',
            '// real clock cycles on it, and restores it (a rollback; outputs must not change)',
            'static int ckt = 0;',
            'static VerilatedContext* vthreads(VerilatedContext* c, unsigned n) { if (n > 1) c->threads(n); return c; }',
            'struct Stepper { virtual bool step() = 0; virtual bool drain() { return false; } virtual ~Stepper() {} bool done = false; std::string po;',
            '  int why = 0; virtual void stuck(int p) const = 0; virtual int64_t at() const = 0;   // what it waits for (an input, or room in output ~why), its time',
            '  uint64_t evc[4] = {}, evn[4] = {}; uint64_t idle = 0, nev = 0;   // (nev: evals so far)',
            '  std::vector<uint64_t> imsg, ichg, ich;   // per input channel: messages, messages changing a value',
            '  uint64_t late = 0;   // words published before a reset that they follow arrived',
            '  uint64_t shut0 = 0;   // values for latches from other partitions that the reset changed at t = 0',
            '  uint64_t sum = 0;    // see sums',
            '  virtual void ckpt(uint64_t& bytes, double& save, double& restore) { bytes = 0; save = restore = 0; }',
            '  virtual void optStats(uint64_t& a, uint64_t& b, uint64_t& c) { a = b = c = 0; }',
            '  virtual uint64_t ngRuns() { return 0; }',
            '#ifdef HDLPDES_STATE', '  virtual void state(FILE*) = 0;   // tools/statecheck.py', '#endif',
            '  virtual void ngDump(FILE*) {} virtual void ngClear() {}' +
            (' virtual void trDump(int) {} uint64_t stc = 0, stn = 0, trc = 0; int64_t trw = -1; };' if self.trace else ' };'),
            '// change gating per partition (HDLPDES_NBAGATE, see gsplit.py); called while the worker',
            '// threads build their partitions, so the list is a thread-safe static',
            'static const char* argv0 = "";',
            'static int ngOn(int p) {',
            '  static const std::vector<int> v = [] {',
            '    std::vector<int> v; const char* e = getenv("HDLPDES_NBAGATE"); std::string s = e ? e : "auto";',
            '    if (s == "auto") {',
            '      std::string f = argv0; f = f.substr(0, f.rfind(\'/\') + 1) + "nbagate.txt"; s = "1";',
            '      if (FILE* h = fopen(f.c_str(), "r")) { char b[4096] = {}; if (fgets(b, sizeof b, h)) s = b; fclose(h); } }',
            '    for (size_t i = 0; i <= s.size();) { size_t j = s.find(\',\', i); if (j == std::string::npos) j = s.size();',
            '      v.push_back(atoi(s.substr(i, j - i).c_str())); i = j + 1; }',
            '    return v; }();',
            '  return v[std::min<size_t>(p, v.size() - 1)]; }',
            '#define EV(k) do { nev++; if (prof) { uint64_t a_ = __rdtsc(); top.eval(); evc[k] += __rdtsc() - a_; evn[k]++; } \\',
            '                   else top.eval(); } while (0)']
        if self.trace:
            # HDLPDES_TRACE=FILE:START:LEN:PERIOD:COUNT (cycles): COUNT windows of LEN cycles, one every PERIOD cycles.
            # They serve four purposes in turn, so that no measurement disturbs another: the evals are recorded; every
            # function of the gated models is timed; the changes of every variable are counted, and in which cycles; the evals
            # are logged and run again at the end of the window, this partition alone, with every function timed. Each partition
            # writes FILE.<p>: function times and runs in the second and the fourth kind of window, change counts, the number of
            # cycles in the third kind and per variable one bit for each of them, and per recorded eval {time, kind | phase
            # index << 8, TSC, TSC settling inputs, changed inputs, bitmap words, ...} (see _stepper)
            L += ['static std::string trf; static int64_t trs = 0, trl = 0, trp = 1, trn = 0;',
                  'static int64_t trWin(int64_t c) { c -= trs; return c >= 0 && c / trp < trn && c % trp < trl ? c / trp : -1; }',
                  'static void trInit() { const char* e = getenv("HDLPDES_TRACE"); if (!e) return; std::string s = e; size_t i = s.find(\':\');',
                  '  trf = s.substr(0, i); if (i != std::string::npos) sscanf(s.c_str() + i, ":%ld:%ld:%ld:%ld", &trs, &trl, &trp, &trn); }',
                  '#undef EV', '#define EV(k) do { nev++; trEv(k); } while (0)']
        for ci, ch in enumerate(self.chans):
            spec = ch["spec"]
            if spec:
                parts = ["nextRst(t)" if c < 0 else f"nextEdge(t, {c}, {e})" for c, e in spec]
                expr = parts[0]
                for q in parts[1:]:
                    expr = f"std::min<int64_t>({expr}, {q})"
                L.append(f'static inline int64_t nxt{ci}(int64_t t) {{ return {expr}; }}')
            else:
                L.append(f'static inline int64_t nxt{ci}(int64_t) {{ return INT64_MAX; }}')
        L += ['#ifdef HDLPDES_STATE', *(f'void V{mn}_state(const void* root, FILE* f);' for mn in dict.fromkeys(self.cls.values()) if mn), '#endif']
        self.stepmask = dict.fromkeys(self.played, 0)
        taped = self.records or bool(self.played)
        L += boundary.runtime(self) if taped else []
        for p in range(k):
            L += boundary.player(self, p) if p in self.played else self._stepper(p)
        L += self._dist_main()
        L += ['int main(int argc, char** argv) {', '  argv0 = argv[0];',
              '  cycles = strtoull(argv[1], 0, 10); seed = strtoull(argv[2], 0, 10);',
              *(['  const char* pof = strcmp(argv[3], "-") ? argv[3] : nullptr; dump = pof != nullptr;'] if not taped else
                ['  const char *pof = strcmp(argv[3], "-") && strcmp(argv[3], "+") ? argv[3] : nullptr, *recd = getenv("HDLPDES_RECORD");',
                 '  dump = recd || strcmp(argv[3], "-");   // ("+": as if the outputs were written)']),
              '  int nthr = atoi(argv[4]); prof = getenv("HDLPDES_PROF") != nullptr; sums = getenv("HDLPDES_SUM") != nullptr;' + (" trInit();" if self.trace else ""),
              '  ckt = getenv("HDLPDES_CKPT_TEST") ? atoi(getenv("HDLPDES_CKPT_TEST")) : 0;',
              '  for (int c = 0; c < K; c++) r[c] = argc > 5 + c ? strtoll(argv[5 + c], 0, 10) : 1;',
              '  int64_t rmax = 1; for (int c = 0; c < K; c++) if (r[c] > rmax) rmax = r[c];',
              '  rst0 = 4 * ((rmax + r[0] - 1) / r[0]); rstT = rst0 * 2 * r[0];',
              f'  {{ static const uint64_t m[] = {{{", ".join(f"{self._evmask([ci])[0]:#x}ull" for ci in range(len(self.chans))) or "0"}}}; evInit(m); }}',
              '  if (getenv("HDLPDES_PROCS")) NR = 1024;',
              '  if (getenv("HDLPDES_RING")) { NR = 2; while (NR < strtoull(getenv("HDLPDES_RING"), 0, 10)) NR *= 2; }',
              '  T = (int64_t)cycles * 2 * r[0];',
              '  // HDLPDES_WARM=cycles: time and profile only what comes after them (steady state)',
              '  uint64_t warm = getenv("HDLPDES_WARM") && !dump && !getenv("HDLPDES_PROCS") ? strtoull(getenv("HDLPDES_WARM"), 0, 10) : 0, msg0 = 0; if (warm >= cycles) warm = 0;',
              '  const int64_t Tend = T; if (warm) T = (int64_t)warm * 2 * r[0];']
        for ci, ch in enumerate(self.chans):
            nw = max(1, (ch["bits"] + 63) // 64)
            L.append(f'  chan[{ci}].init({nw}, room({self._evmask([ci])[0]:#x}ull, {self.stepmask[ch["dst"]]:#x}ull));')
        before, settled = boundary.begin(self) if taped else ([], [])
        serve = ["      if (live) any |= serve(all);"] * bool(self.played)
        L += before
        if self.chans:
            L.append('  startValues();')
        L += settled
        L += ['  if (getenv("HDLPDES_PROCS") && strchr(getenv("HDLPDES_PROCS"), \',\')) return dmain(pof);']
        # (trace builds: time in steps that got somewhere, within the windows)
        go = "any |= P[p]->step();" if not self.trace else \
            "const uint64_t s_ = __rdtsc(); const bool q_ = P[p]->step(); if (q_ && P[p]->trw >= 0) { P[p]->stc += __rdtsc() - s_; P[p]->stn++; } any |= q_;"
        L += [f'  std::vector<Stepper*> P({k}, nullptr);',
              '  auto mk = [&](int p) {', '    switch (p) {']
        for p in range(k):
            L.append(f'      case {p}: P[p] = new S{p}; break;')
        L += ['    } };',
              f'  if (nthr < 1) nthr = 1; if (nthr > {k}) nthr = {k};',
              f'  willSpin(nthr * {max(vthreads(p) for p in range(k))});',
              '  // which thread steps which partition: round-robin, or HDLPDES_MAP=t0,t1,... (one per partition)',
              '  std::vector<std::vector<int>> mine(nthr);',
              '  { const char* e = getenv("HDLPDES_MAP");',
              f'    for (int p = 0; p < {k}; p++) {{ int h = p % nthr; if (e && *e) {{ h = atoi(e) % nthr; while (*e && *e != \',\') e++; if (*e) e++; }}',
              '      mine[h].push_back(p); } }', *(boundary.serve(self) if self.played else []),
              '  std::atomic<int> ready{0}, half{0}, go{0};',
              '  // If no partition has got on for HDLPDES_STALL seconds (60), they wait for each other in a circle, which is a bug of',
              '  // the split or of the runtime: say who waits for whom, and stop',
              '  const double stall = getenv("HDLPDES_STALL") ? atof(getenv("HDLPDES_STALL")) : 60; std::atomic<int> said{0};',
              '  struct Idle { uint64_t n = 0; int64_t at = 0; std::chrono::steady_clock::time_point t; };',
              '  auto wait = [&](Idle& w, int i) { spin(); if (++w.n & 0x3ff) return;',
              '    for (int p : mine[i]) if (!P[p]->done) P[p]->drain();',
              '    if (w.n & 0xfffff) return;',
              '    const auto now = std::chrono::steady_clock::now();',
              '    if (w.n > 0x100000 && std::chrono::duration<double>(now - w.t).count() < stall) return;',
              '    int64_t at = 0; for (auto* p : P) at += p->at();',
              '    if (w.n == 0x100000 || at != w.at) { w.at = at; w.t = now; return; }',
              '    if (said.exchange(1)) for (;;) sleep(1);',
              '    fprintf(stderr, "the partitions wait for each other, nothing has moved for %.0f seconds:\\n", stall);',
              '    for (size_t p = 0; p < P.size(); p++) if (P[p] && !P[p]->done) P[p]->stuck(p);',
              '    fflush(stderr); _exit(4); };',
              '  std::chrono::steady_clock::time_point t0; uint64_t c0 = 0;',
              '  auto work = [&](int i) {',
              '    for (int p : mine[i]) mk(p);',
              '    ready.fetch_add(1); while (ready.load() < nthr) spin();',
              '    for (int seg = warm ? 0 : 1; seg < 2; seg++) {',
              '    if (seg && warm) { half.fetch_add(1); while (!go.load()) spin(); }',
              '    Idle w; for (uint64_t a_ = prof ? __rdtsc() : 0;;) {   // (a_: end of the last round; idle = rounds without progress)',
              '      bool any = false, all = true;',
              '      for (int p : mine[i]) if (!P[p]->done) { ' + go + ' all = false; }', *serve,
              '      if (all) break;',
              '      if (any) w.n = 0; else wait(w, i);',
              '      if (prof) { const uint64_t n_ = __rdtsc(); if (!any && !mine[i].empty()) P[mine[i][0]]->idle += n_ - a_; a_ = n_; }',
              '    } } };',
              '  std::vector<std::thread> th;',
              '  for (int i = 1; i < nthr; i++) th.emplace_back(work, i);',
              '  { // thread 0 starts the clock once everyone has built its models',
              '    for (int p : mine[0]) mk(p);', *(['    if (live) for (int p : players) { mk(p); linked.push_back(static_cast<Player*>(P[p])); }'] if self.played else []),
              '    ready.fetch_add(1); while (ready.load() < nthr) spin();',
              '    t0 = std::chrono::steady_clock::now(); c0 = __rdtsc();',
              '    for (int seg = warm ? 0 : 1; seg < 2; seg++) {',
              '    if (seg && warm) {   // everyone has stopped at the end of the warm-up: start again from here',
              '      while (half.load() < nthr - 1) spin();',
              '      for (auto* p : P) { p->done = false; p->idle = 0; for (int k = 0; k < 4; k++) p->evc[k] = p->evn[k] = 0;',
              '        for (auto& x : p->imsg) x = 0; for (auto& x : p->ichg) x = 0; p->ngClear(); }',
              '      for (auto& c : chan) msg0 += c.prod.load();',
              '      cycles -= warm; T = Tend; t0 = std::chrono::steady_clock::now(); c0 = __rdtsc(); go.store(1); }',
              '    Idle w; for (uint64_t a_ = prof ? __rdtsc() : 0;;) {   // (a_: end of the last round; idle = rounds without progress)',
              '      bool any = false, all = true;',
              '      for (int p : mine[0]) if (!P[p]->done) { ' + go + ' all = false; }', *serve,
              '      if (all) break;',
              '      if (any) w.n = 0; else wait(w, 0);',
              '      if (prof) { const uint64_t n_ = __rdtsc(); if (!any) P[mine[0][0]]->idle += n_ - a_; a_ = n_; }',
              '    } } }',
              '  for (auto& x : th) x.join();',
              '  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count(); const uint64_t c1 = __rdtsc();',
              '  uint64_t msgs = 0; for (auto& c : chan) msgs += c.prod.load(); msgs -= msg0;']
        L += ['  for (int p = 0; p < (int)P.size(); p++) if (P[p]->late) fprintf(stderr, "note: partition %d: another partition asserted a reset "',
              '    "after the design had started; %llu output word(s) changed one clock edge late (HDLPDES_EXACT_RESETS=1 avoids that)\\n", p,',
              '    (unsigned long long)P[p]->late);',
              '  for (int p = 0; p < (int)P.size(); p++) if (P[p]->shut0) fprintf(stderr, "note: partition %d: the reset at time 0 changed %llu value(s) for latches "',
              '    "that come through channels; a latch that it closed can hold another value than in one model, until it opens again\\n", p,',
              '    (unsigned long long)P[p]->shut0);']
        # PO merge
        L += ['  if (pof) {', '    FILE* f = fopen(pof, "w");',
              f'    std::vector<size_t> w({k});',
              f'    for (int p = 0; p < {k}; p++) w[p] = cycles ? P[p]->po.size() / cycles : 0;',
              '    for (uint64_t c = 0; c < cycles; c++) {',
              '      fprintf(f, "%llu ", (unsigned long long)c);']
        recpos = self._po_layout()
        for item in self.po:
            if item[0] == "const" or item[1] in self.played:
                L.append(f"      fputc('{item[1] if item[0] == 'const' else '?'}', f);")
            else:
                _, p, pn, i = item
                L.append(f"      fputc(P[{p}]->po[c * w[{p}] + {recpos[(p, pn)] + i}], f);")
        L += ["      fputc('\\n', f);", '    }', '    fclose(f);', '  }', *(boundary.end(self) if taped else []),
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
              '      printf("%s{\\"idle\\": %llu, \\"state_bytes\\": %llu, \\"save_tsc\\": %.0f, \\"restore_tsc\\": %.0f, "',
              '             "\\"ng_runs\\": %llu, \\"in\\": [", p ? ", " : "", (unsigned long long)P[p]->idle,',
              '             (unsigned long long)by, sv, rs, (unsigned long long)P[p]->ngRuns());',
              '      for (size_t i = 0; i < P[p]->ich.size(); i++) printf("%s[%llu, %llu, %llu]", i ? ", " : "",',
              '        (unsigned long long)P[p]->ich[i], (unsigned long long)P[p]->imsg[i], (unsigned long long)P[p]->ichg[i]);',
              '      printf("]}"); }',
              '    printf("]}\\n"); }',
              *(['  if (!trf.empty()) for (size_t p = 0; p < P.size(); p++) P[p]->trDump(p);'] if self.trace else []),
              '  if (const char* e = getenv("HDLPDES_FNSTAT")) for (size_t p = 0; p < P.size(); p++)   // activity of the gated functions',
              '    if (FILE* f = fopen((std::string(e) + "." + std::to_string(p)).c_str(), "w")) { P[p]->ngDump(f); fclose(f); }',
              '#ifdef HDLPDES_STATE',
              '  if (const char* e = getenv("HDLPDES_STATE")) { FILE* f = fopen(e, "w"); for (auto* p : P) { fputs("=\\n", f); p->state(f); } fclose(f); }',
              '#endif',
              '  if (getenv("HDLPDES_OPT")) for (int p = 0; p < (int)P.size(); p++) { uint64_t a, b, c; P[p]->optStats(a, b, c);',
              '    if (a) fprintf(stderr, "opt p%d: %llu speculations, %llu rollbacks, %llu predicted messages\\n", p,',
              '                   (unsigned long long)a, (unsigned long long)b, (unsigned long long)c); }',
              '  printf("{\\"cycles\\": %llu, \\"wall_sec\\": %.6f, \\"messages\\": %llu, \\"tsc\\": %llu",',
              '         (unsigned long long)cycles, s, (unsigned long long)msgs, (unsigned long long)(c1 - c0));',
              '  if (sums) for (size_t p = 0; p < P.size(); p++) printf("%s\\"%016llx\\"%s", p ? ", " : ", \\"sums\\": [", (unsigned long long)P[p]->sum, p + 1 < P.size() ? "" : "]");',
              '  if (crowded) printf(", \\"crowded\\": %d", ncpu);',
              '  printf("}\\n"); return 0; }']
        return "\n".join(L) + "\n"

    def _dist_main(self):
        """Several processes (phase 4): HDLPDES_PROCS=a,b,... maps partition p to process
        number HDLPDES_PROCS[p]; HDLPDES_THREADS_PER_PROC threads step each process's
        partitions. Every channel between processes is a TCP connection (made on
        loopback before fork(); across machines only this setup would need a rendezvous).
        The thread that owns the producing partition drains the channel's ring after
        each step and sends one frame per batch: per message its time, horizon and
        changed flag, and the values only when they changed (idle buses cost 24 bytes
        per message). A receiving thread per process polls its connections and writes
        the messages into its local rings, so steppers are unchanged. Children write
        their partitions' recorded outputs to files that the parent merges."""
        k = self.k
        nch = max(1, len(self.chans))
        CS = ", ".join(str(ch["src"]) for ch in self.chans) or "0"
        CD = ", ".join(str(ch["dst"]) for ch in self.chans) or "0"
        NW = ", ".join(str(max(1, (ch["bits"] + 63) // 64)) for ch in self.chans) or "1"
        L = ['static bool readn(int fd, void* b, size_t n) { char* p = (char*)b;',
             '  while (n) { ssize_t g = read(fd, p, n); if (g <= 0) return false; p += g; n -= g; } return true; }',
             'static void writen(int fd, const void* b, size_t n) { const char* p = (const char*)b;',
             '  while (n) { ssize_t g = write(fd, p, n); if (g <= 0) { perror("write"); exit(3); } p += g; n -= g; } }',
             f'static const int CS[{nch}] = {{{CS}}}, CD[{nch}] = {{{CD}}}, CNW[{nch}] = {{{NW}}};',
             f'static int txfd[{nch}], rxfd[{nch}]; static uint64_t txpos[{nch}]; static std::atomic<uint64_t> txbytes{{0}}, txframes{{0}}, txmsgs{{0}};',
             f'static std::vector<int> txl[{k}];',
             'static int64_t nxtc(int ci, int64_t t) {', '  switch (ci) {'] + \
            [f'    case {ci}: return nxt{ci}(t);' for ci in range(len(self.chans))] + \
            ['  } return INT64_MAX; }',
             'static Stepper* mkp(int p) {', '  switch (p) {']
        for p in range(k):
            L.append(f'    case {p}: return new S{p};')
        L += ['  } return nullptr; }',
              '// The values before the first clock edge. Registers can start with values of their own, and combinational logic in',
              '// other partitions follows them: build every partition with the start values known so far, until none changes. (The',
              '// partitions that run are built by their own threads and processes, from the result.)',
              'static void startValues() {',
              f'  std::vector<char> todo({k}, 1); int n = 0;'] + ["again:"] * bool(self.played) + [
              '  for (bool any = true; any; n++) { any = false;',
              f'    if (n > {k} + 64) {{ fprintf(stderr, "note: the values before the first clock edge do not settle\\n"); break; }}',
              f'    for (int p = 0; p < {k}; p++) if (todo[p]) {{ todo[p] = 0; delete mkp(p);',
              f'      for (int ci = 0; ci < {nch}; ci++) if (CS[ci] == p) {{ Chan& C = chan[ci]; const uint64_t* w = C.slot(0) + 3;',
              '        if (memcmp(C.first.data(), w, 8 * C.nw)) { memcpy(C.first.data(), w, 8 * C.nw); todo[CD[ci]] = 1; any = true; } } } }'] + (
                  boundary.starts(self) if self.played else []) + [
              '  for (Chan& C : chan) { memset(C.buf, 0, C.nr * C.st * 8); C.prod = 0; } }',
              '// frame: [records, messages], then per record either a changed message {c, h, 1, values}',
              '// or a run of unchanged messages {RUN | n}: the receiver regenerates their times and',
              '// horizons (consecutive messages of a channel fall on consecutive change times: nxt)',
              'static constexpr uint64_t RUN = 1ull << 63;',
              f'static int64_t txlastc[{nch}];',
              'static void flushTx(int p, std::vector<uint64_t>& b) {',
              '  for (int ci : txl[p]) { Chan& C = chan[ci]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
              '    if (txpos[ci] >= pp) continue;',
              '    b.clear(); b.push_back(0); b.push_back(pp - txpos[ci]); uint64_t nrec = 0; bool inrun = false;',
              '    for (uint64_t i = txpos[ci]; i < pp; i++) { const uint64_t* s = C.slot(i);',
              '      if (!s[2] && nxtc(ci, txlastc[ci]) == (int64_t)s[0]) { txlastc[ci] = (int64_t)s[0];   // regenerable',
              '        if (inrun) b.back()++; else { b.push_back(RUN | 1); nrec++; inrun = true; } continue; }',
              '      txlastc[ci] = (int64_t)s[0];',
              '      inrun = false; b.push_back(s[0] + 2); b.push_back(s[1]); b.push_back(s[2]);   // time + 2: never RUN',
              '      b.insert(b.end(), s + 3, s + 3 + C.nw); nrec++; }',
              '    b[0] = nrec;',
              '    writen(txfd[ci], b.data(), 8 * b.size()); txbytes += 8 * b.size(); txframes++; txmsgs += pp - txpos[ci];',
              '    txpos[ci] = pp; C.cons.store(pp, std::memory_order_release); } }',
              'static int dmain(const char* pof) {',
              f'  std::vector<int> po_({k}, 0); int np = 1;',
              '  { const char* e = getenv("HDLPDES_PROCS"); for (int p = 0; p < ' + str(k) + ' && *e; p++) {',
              '      po_[p] = atoi(e); if (po_[p] + 1 > np) np = po_[p] + 1; while (*e && *e != \',\') e++; if (*e) e++; } }',
              '  const int tpp = getenv("HDLPDES_THREADS_PER_PROC") ? atoi(getenv("HDLPDES_THREADS_PER_PROC")) : 1;',
              f'  for (int ci = 0; ci < {nch}; ci++) {{ txfd[ci] = rxfd[ci] = -1; txlastc[ci] = -2;',
              f'    if ({len(self.chans)} == 0 || po_[CS[ci]] == po_[CD[ci]]) continue;',
              '    int ls = socket(AF_INET, SOCK_STREAM, 0); sockaddr_in a{}; a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);',
              '    if (bind(ls, (sockaddr*)&a, sizeof a) || listen(ls, 1)) { perror("listen"); return 3; }',
              '    socklen_t al = sizeof a; getsockname(ls, (sockaddr*)&a, &al);',
              '    int c = socket(AF_INET, SOCK_STREAM, 0); if (connect(c, (sockaddr*)&a, sizeof a)) { perror("connect"); return 3; }',
              '    int sv = accept(ls, nullptr, nullptr); close(ls); int one = 1;',
              '    setsockopt(c, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one); setsockopt(sv, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);',
              '    txfd[ci] = c; rxfd[ci] = sv; txl[CS[ci]].push_back(ci); }',
              '  int rp[2]; if (pipe(rp)) return 3; std::vector<std::array<int, 2>> gp(np); for (auto& g : gp) if (pipe(g.data())) return 3;',
              '  int me = 0; std::vector<pid_t> kids;',
              '  for (int q = 1; q < np; q++) { pid_t pid = fork(); if (pid == 0) { me = q; kids.clear(); break; } kids.push_back(pid); }',
              f'  for (int ci = 0; ci < {nch}; ci++) {{ if (txfd[ci] >= 0 && po_[CS[ci]] != me) close(txfd[ci]); if (rxfd[ci] >= 0 && po_[CD[ci]] != me) close(rxfd[ci]); }}',
              f'  std::vector<int> loc; for (int p = 0; p < {k}; p++) if (po_[p] == me) loc.push_back(p);',
              f'  std::vector<Stepper*> P({k}, nullptr); for (int p : loc) P[p] = mkp(p);',
              '  // receiving thread: incoming connections into the local rings',
              f'  std::vector<int64_t> lastc({nch}, -2);',
              '  std::thread rx([&] { std::vector<pollfd> fds; std::vector<int> cis;',
              f'    for (int ci = 0; ci < {nch}; ci++) if (rxfd[ci] >= 0 && po_[CD[ci]] == me) {{ fds.push_back({{rxfd[ci], POLLIN, 0}}); cis.push_back(ci); }}',
              '    size_t open_ = fds.size(); std::vector<uint64_t> h(3);',
              '    while (open_) { if (poll(fds.data(), fds.size(), -1) < 0) continue;',
              '      for (size_t i = 0; i < fds.size(); i++) { if (fds[i].fd < 0 || !(fds[i].revents & (POLLIN | POLLHUP))) continue;',
              '        const int ci = cis[i]; Chan& C = chan[ci]; uint64_t n;',
              '        if (!readn(fds[i].fd, &n, 8)) { close(fds[i].fd); fds[i].fd = -1; open_--; continue; }',
              '        uint64_t nm; readn(fds[i].fd, &nm, 8); (void)nm;',
              '        uint64_t pr = C.prod.load(std::memory_order_relaxed);',
              '        for (uint64_t m = 0; m < n; m++) { uint64_t w0; readn(fds[i].fd, &w0, 8);',
              '          if (w0 & RUN) { for (uint64_t r_ = 0; r_ < (w0 & ~RUN); r_++) {',
              '              while (pr - C.cons.load(std::memory_order_acquire) >= C.nr) spin();',
              '              uint64_t* s = C.slot(pr); const int64_t c = nxtc(ci, lastc[ci]); s[0] = (uint64_t)c; s[1] = (uint64_t)nxtc(ci, c); s[2] = 0;',
              '              lastc[ci] = c; C.pub(pr++); } continue; }',
              '          while (pr - C.cons.load(std::memory_order_acquire) >= C.nr) spin();',
              '          uint64_t* s = C.slot(pr); s[0] = w0 - 2; readn(fds[i].fd, s + 1, 16); readn(fds[i].fd, s + 3, 8 * C.nw);',
              '          lastc[ci] = (int64_t)s[0]; C.pub(pr++); } } } });',
              '  // start together: children report ready, the parent starts the clock and releases them',
              '  std::chrono::steady_clock::time_point t0;',
              '  if (me) { char x = 1; writen(rp[1], &x, 1); readn(gp[me][0], &x, 1); }',
              '  else { char x; for (int q = 1; q < np; q++) readn(rp[0], &x, 1); t0 = std::chrono::steady_clock::now();',
              '    for (int q = 1; q < np; q++) writen(gp[q][1], &x, 1); }',
              '  const int nt = std::max(1, std::min<int>(tpp, loc.size())); willSpin(np * tpp);',
              '  auto work = [&](int i) { std::vector<uint64_t> b; uint64_t n = 0;',
              '    for (;;) { bool any = false, all = true;',
              '      for (size_t j = i; j < loc.size(); j += nt) { const int p = loc[j];',
              '        if (!P[p]->done) { any |= P[p]->step(); all = false; } flushTx(p, b); }',
              '      if (all) break; if (any) { n = 0; continue; }',
              '      spin(); if (!(++n & 0x3ff)) for (size_t j = i; j < loc.size(); j += nt) if (!P[loc[j]]->done) P[loc[j]]->drain(); } };',
              '  std::vector<std::thread> th; for (int i = 1; i < nt; i++) th.emplace_back(work, i); work(0);',
              '  for (auto& x : th) x.join();',
              f'  for (int ci = 0; ci < {nch}; ci++) if (txfd[ci] >= 0 && po_[CS[ci]] == me) close(txfd[ci]);',
              '  rx.join();',
              '  if (getenv("HDLPDES_TX_STATS")) fprintf(stderr, "proc %d: %llu messages in %llu frames, %llu bytes\\n", me,',
              '    (unsigned long long)txmsgs.load(), (unsigned long long)txframes.load(), (unsigned long long)txbytes.load());',
              '  if (me) { if (pof) for (int p : loc) { FILE* f = fopen((std::string(pof) + ".p" + std::to_string(p)).c_str(), "w");',
              '      fwrite(P[p]->po.data(), 1, P[p]->po.size(), f); fclose(f); } _exit(0); }',
              '  for (pid_t k_ : kids) { int st; waitpid(k_, &st, 0); if (!WIFEXITED(st) || WEXITSTATUS(st)) { fprintf(stderr, "child failed\\n"); return 4; } }',
              '  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();',
              f'  std::vector<std::string> pos({k});',
              f'  for (int p = 0; p < {k}; p++) {{ if (po_[p] == 0) pos[p] = P[p]->po; else if (pof) {{',
              '      FILE* f = fopen((std::string(pof) + ".p" + std::to_string(p)).c_str(), "r"); char buf[65536]; size_t g;',
              '      while ((g = fread(buf, 1, sizeof buf, f)) > 0) pos[p].append(buf, g); fclose(f);',
              '      remove((std::string(pof) + ".p" + std::to_string(p)).c_str()); } }']
        L += ['  if (pof) {', '    FILE* f = fopen(pof, "w");',
              f'    std::vector<size_t> w({k});',
              f'    for (int p = 0; p < {k}; p++) w[p] = cycles ? pos[p].size() / cycles : 0;',
              '    for (uint64_t c = 0; c < cycles; c++) {',
              '      fprintf(f, "%llu ", (unsigned long long)c);']
        recpos = self._po_layout()
        for item in self.po:
            if item[0] == "const" or item[1] in self.played:
                L.append(f"      fputc('{item[1] if item[0] == 'const' else '?'}', f);")
            else:
                _, p, pn, i = item
                L.append(f"      fputc(pos[{p}][c * w[{p}] + {recpos[(p, pn)] + i}], f);")
        L += ["      fputc('\\n', f);", '    }', '    fclose(f);', '  }',
              '  printf("{\\"cycles\\": %llu, \\"wall_sec\\": %.6f, \\"processes\\": %d}\\n", (unsigned long long)cycles, s, np);',
              '  return 0; }']
        return L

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

    def _lookahead(self):
        """Declared sender-side lookahead (spec "lookahead": for a unit output bit, the
        design outputs that hold its value 1, 2, ... cycles of its clock ahead, e.g. the
        stages of a link pipeline). {channel: (L, clock index, {(port, bit): [(port, bit)
        of the sender partition for 1 .. L-1 cycles ahead]})} for channels whose every
        bit is covered, that change only at one clock's rising edges, at phase (0, 0).
        Such a channel's messages are published up to L-1 cycles early, so receivers can
        run that far ahead (frames batched to the lookahead). A wrong declaration shows
        up as a mismatch against monolithic Verilator."""
        if hasattr(self, "_la"):
            return self._la
        self._la = {}
        decl = getattr(self, "la_decl", [])
        if not decl or os.environ.get("HDLPDES_NO_LOOKAHEAD"):
            return self._la
        top = self.post["modules"][self.design]

        def bufmap(m):
            # $pos / $_BUF_ copies: output bit -> input bit
            out = {}
            for c in m["cells"].values():
                if c["type"] in ("$pos", "$_BUF_") and len(c["connections"].get("A", [])) == len(c["connections"].get("Y", [])):
                    for a_, y_ in zip(c["connections"]["A"], c["connections"]["Y"]):
                        if isinstance(a_, int) and isinstance(y_, int):
                            out[y_] = a_
            return out
        pcell = collections.defaultdict(list)          # top net bit -> (partition, port, index)
        for cn, c in top["cells"].items():
            mn = c["type"]
            ps = [q for q, m in self.mods.items() if m == mn]
            if not ps:
                continue
            for pn, bits in c["connections"].items():
                for i, x in enumerate(bits):
                    if isinstance(x, int):
                        pcell[x].append((ps[0], pn, i))

        def part_out(x, p):
            return next(((pn, i) for pp, pn, i in pcell.get(x, []) if pp == p and self.post["modules"][self.mods[p]]["ports"][pn]["direction"] == "output"), None)
        srcmap = {}
        for d in decl:
            for p, mn in self.mods.items():
                M = self.post["modules"][mn]
                if d["unit"] not in M["cells"]:
                    continue
                x = M["cells"][d["unit"]]["connections"][d["port"]][d["bit"]]
                mb = bufmap(M)
                fwd = collections.defaultdict(list)
                for y_, a_ in mb.items():
                    fwd[a_].append(y_)
                near, stk = set(), [x]
                while stk:
                    y_ = stk.pop()
                    if y_ not in near:
                        near.add(y_)
                        stk += fwd.get(y_, [])
                for pn, q in M["ports"].items():
                    if q["direction"] != "output":
                        continue
                    for i, b in enumerate(q["bits"]):
                        if b in near:
                            srcmap[(p, pn, i)] = [part_out(top["ports"][d["state"]]["bits"][k], p) for k in d["future"]]
        for ci, ch in enumerate(self.chans):
            if len(ch["spec"]) != 1 or ch["spec"][0][1] != 1 or ch["spec"][0][0] < 0 or ch["phase"] != (0, 0) or ch["blocks"]:
                continue
            fm = {}
            for pn in ch["ports"]:
                for i in range(ch["layout"][pn][1]):
                    f = srcmap.get((ch["src"], pn, i))
                    if not f or None in f:
                        fm = None
                        break
                    fm[(pn, i)] = f
                if fm is None:
                    break
            if fm:
                self._la[ci] = (1 + min(len(f) for f in fm.values()), ch["spec"][0][0], fm)
        return self._la

    def _opt_members(self, p, ins, outs):
        """Optimistic execution for partition p (HDLPDES_OPT=1). A step blocked on input
        channel i, whose values rarely change, assumes they do not: it saves a checkpoint
        (the Verilator model's state and the stepper's own), keeps going for up to
        HDLPDES_OPT_D primary half-cycles, buffers its outputs instead of publishing them
        and keeps the input slots it reads. A message on a speculated channel that changes
        a value for a time the step already ran past restores the checkpoint (the inputs
        are re-read from the kept slots) and pauses speculation on that channel; once
        every speculated channel's horizon has passed the current time (at a time-step
        boundary) the buffered outputs are published in order. Receivers never see a
        speculative value, so there are no anti-messages: optimism only takes the wait
        for a rarely-changing input off this partition's critical path."""
        NI = max(1, len(ins))
        L = ['  bool spec = false, optok = false; int64_t ts = 0, specD = 1; uint64_t specm = 0;',
             f'  int64_t B[{NI}] = {{}}, nospec[{NI}] = {{}}; uint64_t cmsg[{NI}] = {{}}, cchg[{NI}] = {{}};',
             '  std::vector<char> ckroot; std::vector<uint64_t> sbuf; std::vector<uint64_t> cklast;',
             f'  int64_t ck_t = 0, ck_rect = 0, ck_lh[{NI}]; bool ck_pend = false; int ck_rstv = 0, ck_ph = 0;',
             f'  uint64_t ck_cur[{NI}]; size_t ck_po = 0;',
             '  uint64_t nspec = 0, nroll = 0, ncommit = 0;',
             f'  int64_t pubhi[{max(1, len(outs))}];',
             '  // value prediction for narrow channels (<= 64 bits): history of the last 16 messages',
             '  // (time, horizon, effective value) and the queue of predicted messages applied ahead',
             f'  uint64_t hw_[{NI}][16] = {{}}, effw[{NI}] = {{}}; int64_t hc_[{NI}][16] = {{}}, hh_[{NI}][16] = {{}}; uint32_t hn_[{NI}] = {{}};',
             f'  uint64_t ck_hw[{NI}][16], ck_effw[{NI}]; int64_t ck_hc[{NI}][16], ck_hh[{NI}][16]; uint32_t ck_hn[{NI}];',
             f'  std::vector<std::array<int64_t, 3>> pq[{NI}]; size_t pqh[{NI}] = {{}};',
             '  uint64_t npred = 0;',
             '  // speculative assumptions in order (input, bound): every buffered output records how',
             '  // many had been made when it was produced, and is released once those are confirmed',
             f'  std::vector<std::pair<int, int64_t>> bev; size_t cpre = 0; int64_t alh[{NI}], ck_alh[{NI}];',
             '  void hist(int i, int64_t c, int64_t h, uint64_t w) { const uint32_t k = hn_[i]++ & 15; hc_[i][k] = c; hh_[i][k] = h; hw_[i][k] = w; }',
             '  // next message of a periodic channel (a divided clock): constant spacing and horizon',
             '  // offset, values repeating with a period of 1-6 messages over the last 12',
             '  bool predictNext(int i, int64_t& c, int64_t& h, uint64_t& w) {',
             '    int64_t sc[28], sh[28]; uint64_t sw[28]; int n = 0; const uint32_t hn = hn_[i];',
             '    for (uint32_t k = hn > 16 ? hn - 16 : 0; k < hn; k++) { sc[n] = hc_[i][k & 15]; sh[n] = hh_[i][k & 15]; sw[n] = hw_[i][k & 15]; n++; }',
             '    for (size_t k = pqh[i]; k < pq[i].size() && n < 28; k++) { sc[n] = pq[i][k][0]; sh[n] = pq[i][k][1]; sw[n] = (uint64_t)pq[i][k][2]; n++; }',
             '    if (n < 12) return false;',
             '    const int64_t d = sc[n - 1] - sc[n - 2], ho = sh[n - 1] - sc[n - 1]; if (d <= 0) return false;',
             '    for (int k = n - 12; k < n - 1; k++) if (sc[k + 1] - sc[k] != d || sh[k] - sc[k] != ho) return false;',
             '    for (int P = 1; P <= 6; P++) { bool ok = true;',
             '      for (int k = n - 12 + P; k < n && ok; k++) ok = sw[k] == sw[k - P];',
             '      if (ok) { c = sc[n - 1] + d; h = c + ho; w = sw[n - P]; return true; } }',
             '    return false; }',
             '  void optInit() {',
             '    const char* e = getenv("HDLPDES_OPT"); const char* d = getenv("HDLPDES_OPT_D");',
             '    const size_t mx = getenv("HDLPDES_OPT_MAXSTATE") ? strtoull(getenv("HDLPDES_OPT_MAXSTATE"), 0, 10) : 1u << 20;',
             f'    optok = e && atoi(e) && sizeof(*top.rootp) <= mx && !ckt; if (d) specD = atoll(d);',
             f'    for (int j = 0; j < {max(1, len(outs))}; j++) pubhi[j] = -1;',
             f'    for (int i = 0; i < {NI}; i++) alh[i] = -2;',
             '    ckroot.resize(sizeof(*top.rootp)); }']
        # last-value buffers of the outputs belong to the state
        lasts = [(j, max(1, (ch["bits"] + 63) // 64)) for j, (ci, ch) in enumerate(outs)]
        L.append('  void save() {')
        L.append('    memcpy(ckroot.data(), (void*)top.rootp, ckroot.size());')
        L.append(f'    ck_t = t; ck_rect = rect; ck_pend = pend; ck_rstv = rstv; ck_ph = ph; ck_po = po.size();')
        L.append(f'    memcpy(ck_cur, cur, sizeof(cur)); memcpy(ck_lh, lh, sizeof(lh)); cklast.clear();')
        L.append('    memcpy(ck_hw, hw_, sizeof(hw_)); memcpy(ck_hc, hc_, sizeof(hc_)); memcpy(ck_hh, hh_, sizeof(hh_));')
        L.append('    memcpy(ck_hn, hn_, sizeof(hn_)); memcpy(ck_effw, effw, sizeof(effw)); memcpy(ck_alh, alh, sizeof(alh));')
        for j, nw in lasts:
            L.append(f'    cklast.insert(cklast.end(), last{j}, last{j} + {nw});')
        L.append('  }')
        L.append('  void rollback(int i) {')
        L.append('    memcpy((void*)top.rootp, ckroot.data(), ckroot.size());')
        L.append('    t = ck_t; sync(); rect = ck_rect; pend = ck_pend; rstv = ck_rstv; ph = ck_ph; po.resize(ck_po);')
        L.append('    memcpy(cur, ck_cur, sizeof(cur)); memcpy(lh, ck_lh, sizeof(lh));')
        L.append('    memcpy(hw_, ck_hw, sizeof(hw_)); memcpy(hc_, ck_hc, sizeof(hc_)); memcpy(hh_, ck_hh, sizeof(hh_));')
        L.append('    memcpy(hn_, ck_hn, sizeof(hn_)); memcpy(effw, ck_effw, sizeof(effw)); memcpy(alh, ck_alh, sizeof(alh)); bev.clear(); cpre = 0;')
        L.append(f'    for (int k_ = 0; k_ < {NI}; k_++) {{ pq[k_].clear(); pqh[k_] = 0; }}')
        L.append('    size_t o_ = 0;')
        for j, nw in lasts:
            L.append(f'    memcpy(last{j}, cklast.data() + o_, {8 * nw}); o_ += {nw};')
        L.append('    (void)o_; sbuf.clear(); spec = false; specm = 0; nroll++;')
        L.append('    nospec[i] = t + 64 * r[0];   // back off on that channel')
        L.append(f'    for (int k_ = 0; k_ < {NI}; k_++) B[k_] = 0;')
        L.append('  }')
        narrow = {i for i, (ci, ch) in enumerate(ins) if ch["bits"] <= 64 and i < 64}
        L.append('  bool applyI(int i, const uint64_t* w) {')
        L.append('    switch (i) {')
        for i in sorted(narrow):
            L.append(f'      case {i}: return apply{i}(w);')
        L.append('      default: return false; } }')
        L.append('  bool trySpec(int i, int64_t bound) {')
        L.append('    if (!optok || i >= 64 || t < nospec[i]) return false;')
        L.append(f'    static const bool nar[{NI}] = {{{", ".join("true" if i in narrow else "false" for i in range(NI))}}};')
        L.append('    int64_t c, h; uint64_t w; const bool per = nar[i] && predictNext(i, c, h, w);')
        L.append('    if (!per && (cmsg[i] < 32 || cchg[i] * 16 > cmsg[i])) return false;')
        L.append('    if (t >= (spec ? ts : t) + specD) return false;')
        L.append('    if (!spec) { save(); spec = true; ts = t; nspec++; }')
        L.append('    if (per) {   // apply predicted messages until they cover the bound')
        L.append('      int n_ = 0;')
        L.append('      while (lh[i] < bound && n_++ < 16 && predictNext(i, c, h, w)) {')
        L.append('        if (applyI(i, &w)) pend = true; pq[i].push_back({c, h, (int64_t)w}); lh[i] = h; npred++; }')
        L.append('      if (lh[i] < bound) { specm |= 1ull << i; if (bound > B[i]) B[i] = bound; bev.push_back({i, bound}); return false; } }')
        L.append('    specm |= 1ull << i; if (bound > B[i]) B[i] = bound; bev.push_back({i, bound}); return true; }')
        # check: drain speculated channels' messages with c < t
        L.append('  int specCheck() {')
        L.append('    bool ok = true; int64_t safe = INT64_MAX;')
        for i, (ci, ch) in enumerate(ins):
            if i >= 64:
                break
            if ch["bits"] <= 64:
                L += [f'    if (specm >> {i} & 1) {{ Chan& C = chan[{ci}]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
                      f'      while (cur[{i}] < pp) {{ const uint64_t* s = C.slot(cur[{i}]);',
                      f'        const bool pr_ = pqh[{i}] < pq[{i}].size(); if (!pr_ && (int64_t)s[0] >= B[{i}]) break;',
                      f'        const uint64_t ew = s[2] ? s[3] : effw[{i}];',
                      f'        if (pr_) {{ const auto& f = pq[{i}][pqh[{i}]]; if (f[0] != (int64_t)s[0] || (uint64_t)f[2] != ew) {{ rollback({i}); return -1; }} pqh[{i}]++; }}',
                      f'        else {{ if (s[2]) {{ rollback({i}); return -1; }} lh[{i}] = (int64_t)s[1]; }}',
                      f'        effw[{i}] = ew; alh[{i}] = (int64_t)s[1]; hist({i}, (int64_t)s[0], (int64_t)s[1], ew); cmsg[{i}]++; cchg[{i}] += s[2] != 0; cur[{i}]++; }}',
                      f'      if (pqh[{i}] >= pq[{i}].size()) {{ pq[{i}].clear(); pqh[{i}] = 0; }}',
                      f'      const int64_t sf_ = pqh[{i}] < pq[{i}].size() ? pq[{i}][pqh[{i}]][0] : lh[{i}];',
                      f'      if (pqh[{i}] < pq[{i}].size() || lh[{i}] < B[{i}]) {{ ok = false; if (sf_ < safe) safe = sf_; }} }}']
            else:
                L += [f'    if (specm >> {i} & 1) {{ Chan& C = chan[{ci}]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
                      f'      while (cur[{i}] < pp) {{ const uint64_t* s = C.slot(cur[{i}]); if ((int64_t)s[0] >= B[{i}]) break;',
                      f'        if (s[2]) {{ rollback({i}); return -1; }}',
                      f'        cmsg[{i}]++; lh[{i}] = alh[{i}] = (int64_t)s[1]; cur[{i}]++; }}',
                      f'      if (lh[{i}] < B[{i}]) {{ ok = false; if (lh[{i}] < safe) safe = lh[{i}]; }} }}']
        L.append('    while (cpre < bev.size() && alh[bev[cpre].first] >= bev[cpre].second) cpre++;')
        L.append('    (void)safe; release();')
        L.append('    return ok && cpre == bev.size() ? 1 : 0; }')
        L.append('  void release() {')
        L.append('    size_t k_ = 0, o_ = 0;')
        L.append('    while (k_ < sbuf.size()) { const int j = (int)sbuf[k_]; const bool go = sbuf[k_ + 1] <= cpre; const uint64_t* s = sbuf.data() + k_ + 2;')
        L.append('      size_t n_ = 0;')
        L.append('      switch (j) {')
        for j, (ci, ch) in enumerate(outs):
            nw = max(1, (ch["bits"] + 63) // 64)
            L.append(f'        case {j}: n_ = 2 + 3 + {nw};')
            L.append(f'          if (go && (int64_t)s[0] > pubhi[{j}]) {{ while (pr[{j}] - chan[{ci}].cons.load(std::memory_order_acquire) >= chan[{ci}].nr) spin();')
            L.append(f'            memcpy(chan[{ci}].slot(pr[{j}]), s, {8 * (3 + nw)}); chan[{ci}].pub(pr[{j}]++); pubhi[{j}] = (int64_t)s[0]; }}')
            L.append('          break;')
        L.append('        default: n_ = sbuf.size() - k_; }')
        L.append('      if (!go) { if (o_ != k_) memmove(sbuf.data() + o_, sbuf.data() + k_, 8 * n_); o_ += n_; }')
        L.append('      k_ += n_; }')
        L.append('    sbuf.resize(o_); }')
        L.append('  void commit() {')
        L.append('    cpre = bev.size(); release(); bev.clear(); cpre = 0; spec = false; specm = 0; ncommit++;')
        for i, (ci, ch) in enumerate(ins):
            L.append(f'    chan[{ci}].cons.store(cur[{i}], std::memory_order_release); B[{i}] = 0;')
        L.append('  }')
        return L

    def _phases(self, p):
        """The phases after (0, 0) at which partition p has work in a time step: {phase: {"outs": [(index among its output
        channels, channel, its description)] to publish, "ck": [channels] that clock flops now, "latch": [channels] that
        changed a latch input before, to settle it}}."""
        Z, extra = (0, 0), collections.defaultdict(lambda: {"outs": [], "ck": [], "latch": []})
        for j, (ci, ch) in enumerate((ci, ch) for ci, ch in enumerate(self.chans) if ch["src"] == p):
            if ch["phase"] > Z:
                extra[ch["phase"]]["outs"].append((j, ci, ch))
        eck = {ci: (self.chans[ci]["phase"][0] + lo, 0) for ci, (lo, hi) in self.ckin[p].items()}  # first eval
        for ci, P in eck.items():
            if P > Z:
                extra[P]["ck"].append(ci)
        for ci in self.latchin[p]:
            P = max((self.chans[ci]["phase"][0], self.chans[ci]["phase"][1] + 1), self.chans[ci]["late"])
            if ci in eck and eck[ci] > P:
                continue      # it also clocks logic here: applied (to the latch too) at that phase
            if P > Z:
                extra[P]["latch"].append(ci)
        return extra

    def _asks(self, mn):
        """For the change gate (nbagate.transform): the output ports of a partition with this model that it publishes after
        an eval that runs no clocked logic, per phase, and the ports it publishes after the others. self.ask gets the
        numbers of the lists: {(partition, phase or None: the others): number, from 1 on}."""
        comb, edge = [], set()
        for p in range(self.k):
            if self.cls[p] != mn:
                continue
            ph = self._phases(p)
            quiet = {P for P, x in ph.items() if x["outs"] and not x["ck"] and not x["latch"]}
            by = collections.defaultdict(set)
            for ch in self.chans:
                if ch["src"] == p:
                    (by[ch["phase"]] if ch["phase"] in quiet else edge).update(self.pname[(p, pn)] for pn in ch["ports"])
            for ci, (_, _, fm) in self._lookahead().items():
                if self.chans[ci]["src"] == p:
                    edge.update(self.pname[(p, pn)] for v in fm.values() for pn, _ in v)
            for P, ports in sorted(by.items()):
                if sorted(ports) not in comb:
                    comb.append(sorted(ports))
                self.ask[(p, P)] = comb.index(sorted(ports)) + 1
        for p in range(self.k):
            if self.cls[p] == mn:
                self.ask[(p, None)] = len(comb) + 1
        return {"comb": comb, "edge": sorted(edge)}

    def _schedule(self, p):
        """The phases after (0, 0) at which partition p evaluates in a time step, and for
        each the input channels (indices into this partition's input list) that must be
        applied first: [(phase, "ck" | "comb", [input index])]. Shared by the runtime
        generator (_stepper) and the schedule replay (predict)."""
        ins = [(ci, ch) for ci, ch in enumerate(self.chans) if ch["dst"] == p]
        Z = (0, 0)
        iidx = {ci: i for i, (ci, _) in enumerate(ins)}
        eck = {ci: (self.chans[ci]["phase"][0] + lo, 0) for ci, (lo, hi) in self.ckin[p].items()}
        extra = self._phases(p)
        levels = sorted(extra)
        out = []
        for P in levels:
            x = extra[P]
            if x["ck"]:
                # flops clocked by a clock input update now: every input below this phase
                # (but no clock input whose own phase comes later) must be applied
                need = [i for i, (ci, ch) in enumerate(ins) if ch["phase"] < P and eck.get(ci, Z) <= P]
                if not os.environ.get("HDLPDES_FULL_NEED"):
                    # only what the clocked logic can sample, the clocks, and the fan-in
                    # of this phase's outputs and latches
                    sel = self._ck_need(p, x["ck"]) | set(x["latch"]) | \
                        {d for _, _, ch in x["outs"] for d in ch["deps"] + ch["ckdeps"]}
                    need = [i for i in need if ins[i][0] in sel]
            else:
                need = sorted({iidx[d] for _, _, ch in x["outs"] for d in ch["deps"] + ch["ckdeps"]} |
                              {iidx[ci] for ci in x["latch"]})
                early = [ins[i][0] for i in need if eck.get(ins[i][0], Z) > P]
                # a gated copy of a clock input published before that clock's flops run:
                # running them now is exact when no other input arrives in between (the
                # flops see every input below their phase; a clock input in between clocks its
                # own logic at its own phase): apply all inputs below P
                late = max((eck[c] for c in early), default=Z)
                if early and not [ci for ci, ch in ins if P <= ch["phase"] < late and ci not in early
                                  and iidx[ci] not in need and eck.get(ci, Z) < late]:
                    need = sorted(set(need) | {i for i, (ci, ch) in enumerate(ins)
                                               if ch["phase"] < P and eck.get(ci, Z) <= P})
                    # (but not if one of these outputs is the value from before that clock's registers change, see _early_versions)
                    mixed = {ch["dst"] for _, _, ch in x["outs"] for pn in ch["ports"] if (p, pn) in self.early
                             for c in early for n in self.port_deps[(p, self.early[(p, pn)])][1]
                             if n[0] == self.chans[c]["src"] and n[1] in self.chans[c]["ports"]}
                    if mixed:
                        raise self._unsupported(f"partition {p}: p{', p'.join(map(str, sorted(mixed)))} samples a value that follows a clock from "
                                                f"p{', p'.join(str(self.chans[c]['src']) for c in early)} at once and through registers on it; not "
                                                "supported between partitions", sorted({p} | mixed))
                    early = []
                if early:
                    src = sorted({self.chans[c]["src"] for c in early})
                    e = self._unsupported(f"partition {p}: an output at phase {P} depends combinationally on input(s) from "
                                          f"p{', p'.join(map(str, src))} that also clock logic here one level later; not "
                                          "supported", [p] + src)
                    e.loops = {(p, pn) for c in early if self.chans[c]["src"] == p for pn in self.chans[c]["ports"]}
                    raise e
            out.append((P, "ck" if x["ck"] else "comb", need))
        # A value and its earlier versions (_early_versions) are one input. A message says so if its value is the one that
        # an earlier version of the same moment has brought: whoever waits for the later one needs that one too.
        vers, older = collections.defaultdict(list), collections.defaultdict(set)
        for i, (_, ch) in enumerate(ins):
            for pn in ch["ports"]:
                vers[(ch["src"], self.early.get((ch["src"], pn), pn))].append(i)
        for xs in vers.values():
            for i in xs if len(xs) > 1 else ():
                older[i] |= {j for j in xs if ins[j][1]["phase"] < ins[i][1]["phase"]}
        out = [(P, kind, sorted(set(need).union(*(older[i] for i in need)))) for P, kind, need in out]
        # the data of a latch not before its enable (see _latch_inputs)
        at = {ins[i][0]: n for n in range(len(out) - 1, -1, -1) for i in out[n][2]}
        bad = {self.chans[e]["src"] for d, e in self.latchorder[p] if at.get(d, len(out)) < at.get(e, len(out))}
        if bad:
            e = self._unsupported(f"partition {p}: an output depends on data of a latch that is closed in the same moment by p{', p'.join(map(str, sorted(bad)))}; not "
                                  "supported between partitions", sorted({p} | bad))
            e.loops = {(p, pn) for d, c in self.latchorder[p] if self.chans[c]["src"] == p and at.get(d, len(out)) < at.get(c, len(out)) for pn in self.chans[c]["ports"]}
            raise e
        return out

    def same_step(self):
        """Channels whose message of a time step the receiver waits for within that step:
        the need sets of its phases (_schedule) and gated copies of primary clocks. Between
        machines each one adds a network latency to the cycle (tools/procmap.py)."""
        out = set()
        for p in range(self.k):
            ins = [(ci, ch) for ci, ch in enumerate(self.chans) if ch["dst"] == p]
            out |= {ins[i][0] for _, _, need in self._schedule(p) for i in need}
            out |= {ci for ci, ch in ins if ch["phase"] < (0, 0)}
        return out

    def predict(self, vt, R=None, mono=1.36e6):
        """Predicted time per cycle (TSC) by replaying the runtime's schedule (see
        replay_schedule). The structure (per partition: main- and derived-clock work, the
        phases of _schedule and, per phase, the (sender, phase) of each channel it waits
        for, and the senders of every input) is saved to <build dir>/schedule.json, so
        the replay can be rerun with other costs without the analysis."""
        d = os.path.join("build", "gsplit", self.design)
        W = json.load(open(os.path.join(d, "unitwork.json")))
        cj = json.load(open(os.path.join(d, "cdcmap.json"))) if os.path.exists(os.path.join(d, "cdcmap.json")) else {}
        lv = cj.get("levels", {})
        k = self.k
        units = [[] for _ in range(k)]
        for P, q in self.unit_assign.items():
            ls = list(lv.get(P, {}).values())
            units[q].append([P, W.get(P, 0.0), (sum(1 for x in ls if x >= 0) / len(ls)) if ls else 0.0])
        ins = [[(ci, ch) for ci, ch in enumerate(self.chans) if ch["dst"] == p] for p in range(k)]
        st = {"k": k, "units": units,
              "srcs": [sorted({ch["src"] for _, ch in ins[p] if ch["src"] != p}) for p in range(k)],
              "sched": [[[list(P), kind, [[ins[p][i][1]["src"], list(ins[p][i][1]["phase"])] for i in need
                                          if ins[p][i][1]["src"] != p]]
                         for P, kind, need in self._schedule(p)] for p in range(k)]}
        open(os.path.join(self.dir, "schedule.json"), "w").write(json.dumps(st))
        return replay_schedule(st, vt, R or k, mono)

    def _evmask(self, cis):
        """(edges at which one of these channels changes, as evt's bits; whether one changes with the reset)."""
        m, rs = 0, False
        for ci in cis:
            for c, e in self.chans[ci]["spec"]:
                if c < 0:
                    rs = True
                else:
                    m |= 1 << (2 * c + (0 if e else 1))
        return m, rs

    def _stepper(self, p):
        mn = self.mods[p]
        pn_ = lambda pn: self.pname[(p, pn)]  # noqa: E731
        ins = [(ci, ch) for ci, ch in enumerate(self.chans) if ch["dst"] == p]
        outs = [(ci, ch) for ci, ch in enumerate(self.chans) if ch["src"] == p]
        clocks = sorted({(r[4], r[1]) for r in self.pin[p] if r[0] == "clock"})
        pis = [r for r in self.pin[p] if r[0] == "pi"]
        rst = [r for r in self.pin[p] if r[0] == "reset"]
        consts = [r for r in self.pin[p] if r[0] == "const"]
        # Data inputs change when their clock has fallen. Registers that they reset there have to be in their new state before the next
        # clock edge, which samples them: if no eval has come in between, one more is needed (arst; the bits that matter, per port)
        arst = self._asyncbits(mn) if any(r[1] in self._asyncports(mn) for r in pis) else {}
        arst = {r[1]: arst[r[1]] for r in pis if arst.get(r[1], set()) & {*range(r[2], r[2] + r[3])}}
        ev = {self.clocks.index(c) for c, _ in clocks} | {self.dom[r[4]] for r in pis}
        if rst:
            ev.add(0)
        Z = (0, 0)
        iidx = {ci: i for i, (ci, _) in enumerate(ins)}
        ckin, latchin = self.ckin[p], self.latchin[p]
        extra = self._phases(p)
        plain = [(j, ci, ch) for j, (ci, ch) in enumerate(outs) if ch["phase"] <= Z]
        levels = sorted(extra)
        sched = {P: need for P, _, need in self._schedule(p)}
        closers = {i for i, (_, ch) in enumerate(ins) if any((ch["src"], pn) in self.latchshut[p] for pn in ch["ports"])}
        # inputs a falling-edge eval need not wait for: they change only at rising edges,
        # reach no latch, clock nothing here, and no output that changes at a falling edge
        # depends on them combinationally. Verilator settles input changes before the
        # clock edge of the same eval(), so applying them just before the next rising
        # edge's eval is exact; the falling-edge eval no longer waits for the sender's
        # later phases (a receiver of same-step values that re-evaluates after the edge).
        # Opt-in (HDLPDES_DEFER=1): neutral on Earl Grey, ~1% slower on rocket_s4
        falldeps = {d for _, ch in outs if any(e == 0 for _, e in ch["spec"]) for d in ch["deps"] + ch["ckdeps"]}
        defer = set() if self.negedge or self._haslatch(self.mods[p]) or not os.environ.get("HDLPDES_DEFER") else {
            ci for ci, ch in ins if ch["phase"] >= Z and ch["spec"] and all(c >= 0 and e == 1 for c, e in ch["spec"])
            and ci not in ckin and ci not in falldeps}
        rising = f"ev & {sum(1 << (2 * c) for c in range(len(self.clocks))):#x}ull" if self.clocks else "true"

        def chg(cis, more=0):
            "C++ condition: one of these channels changes now (more: further edges)"
            m, rs = self._evmask(cis)
            m |= more
            return " || ".join([f"(ev & {m:#x}ull)"] * bool(m) + ["t == 0 || t == rstT"] * rs) or "false"

        def nxt(ci):
            "C++ expression: the next change of a channel after the current time"
            m, rs = self._evmask([ci])
            if not m:
                return f"nxt{ci}(t)"
            a = f"(LP ? t + nd[{ci}][ti] : nxt{ci}(t))"
            return f"std::min<int64_t>({a}, nextRst(t))" if rs else a
        def ch_src_is(ci, p_):
            return self.chans[ci]["src"] == p_
        # optimism (HDLPDES_OPT=1 at generation): see _opt_members
        opt = bool(os.environ.get("HDLPDES_OPT")) and vthreads(p) == 1 and not defer
        if self.records and (opt or self._lookahead()):
            sys.exit("a split that records does not send anything ahead of time (HDLPDES_OPT, a spec with lookahead)")
        if opt and (self.early or self.latein):
            sys.exit("HDLPDES_OPT: boundary values that are published several times in a time step, or after all of its clock events, are not supported")
        # Signals of this partition that a receiver gets several times in a step, all for the same input: the channels share the
        # last values (bo: sent, bi: received; see _layouts). So a message says "changed" if its values are not those which the
        # receiver has, whichever channel brought them.
        blocks = {"o": sorted({b[0] for _, ch in outs for b in ch["blocks"]}), "i": sorted({b[0] for _, ch in ins for b in ch["blocks"]})}

        def parts(x, n, ch):
            "Where the words of a message are kept: [(first word, words, array, its number)] (x: o sent, i received; n: the channel's number there)"
            return [(0, ch["own"], f"{'last' if x == 'o' else 'li'}{n}", n)] * bool(ch["own"]) + \
                [(w0, nb, f"b{x}{blocks[x].index(cs)}", blocks[x].index(cs)) for cs, w0, nb in ch["blocks"]]

        def kept(x, n, ch, k):
            "C++ expression: word k of the last message"
            return next(f"{a}[{k - w0}]" for w0, nb, a, _ in parts(x, n, ch) if w0 <= k < w0 + nb)
        NI, NO = max(1, len(ins)), max(1, len(outs))
        L = [f'struct S{p} final : Stepper {{',
             '  VerilatedContext ctx;',
             f'  V{self.cls[p]} top{{vthreads(&ctx, {vthreads(p)})}};',
             '  int64_t t = 0, rect = -1; bool pend = false; int rstv = -1, nrst = 0; int ph = 0;',
             *(['  bool arst = false;   // a data input that resets registers has changed since the last eval'] if arst else []),
             '  uint32_t ti = 0; uint64_t ev = 0;   // t modulo the hyperperiod, the clock edges at t',
             '  void sync() { if (LP) { ti = (uint32_t)(t % LP); ev = evt[ti]; } else ev = evOf(t); }',
             f'  void tick() {{ {"arst &= pend; " if arst else ""}t++; if (LP) {{ if (++ti == LP) ti = 0; ev = evt[ti]; }} else ev = evOf(t); }}',
             f'  uint64_t cur[{NI}] = {{}}; int64_t lh[{NI}];',
             f'  uint64_t pr[{NO}] = {{}}, cc[{NO}] = {{}};']
        if opt:
            L += self._opt_members(p, ins, outs)
        if self.trace:
            gt = self.cls[p] in getattr(self, "gated", ())
            nw = self._ngwords(self.cls[p]) if gt else 0
            fall = getattr(self, "skipfall", {}).get(p)
            # (a phase is recorded by its number among the levels: the states of ph can have others in between, see closers below)
            lvl = [0] + [n for n, P in enumerate(levels, 1) for _ in range(2 if closers & set(sched[P]) else 1)]
            if len(lvl) > len(levels) + 1:
                L.append(f'  static constexpr uint32_t lvl[] = {{{", ".join(map(str, lvl))}}};')
            L += ['  std::vector<uint32_t> tb; std::vector<uint32_t> chg;',
                  '  void trFall() {' + "".join(f" top.rootp->__Vtrigprevexpr___TOP__{v} = top.{c};" for v, c in fall or ()) + ' }'] + \
                (['  // the log of a window: the model before it, the input ports and the kind (1: a skipped falling edge, else 2 * __VgAsk) of each eval',
                  '  std::vector<char> rs, re, rl, rk; int64_t rw = -1; std::vector<uint64_t> ht; std::vector<uint32_t> hn; int nagain = 0, nbad = 0;',
                  '  void trLog(int64_t w, char kind) {',
                  '    auto& R = *top.rootp; const size_t n = sizeof R.__VgShadow;',
                  '    if (w >= 0 && w % 4 != 3) w = -1;',
                  '    if (w != rw) { if (rw >= 0) trAgain(); rw = w; rl.clear(); rk.clear(); if (w >= 0) rs.assign((char*)&R, (char*)(&R + 1)); }',
                  '    if (w >= 0) { rl.insert(rl.end(), R.__VgPorts(), R.__VgPorts() + n); rk.push_back(kind); } }',
                  '  void trAgain() {                           // run them again, and time the functions (once the caches are warm)',
                  '    auto& R = *top.rootp; const size_t n = sizeof R.__VgShadow, ns = std::size(R.__VgAt);',
                  '    re.assign((char*)&R, (char*)(&R + 1)); memcpy((void*)&R, rs.data(), rs.size());',
                  '    ht.resize(ns); hn.resize(ns); R.__VgRt = 0; for (auto& x : R.__VgAt) x = 0; for (auto& x : R.__VgAn) x = 0;',
                  '    for (size_t i = 0; i < rk.size(); i++) { memcpy(R.__VgPorts(), rl.data() + i * n, n);',
                  '      R.__VgTime = 8 * i >= rk.size(); R.__VgAsk = rk[i] >> 1; if (rk[i] & 1) trFall(); else top.eval(); }',
                  '    for (size_t i = 0; i < ns; i++) { ht[i] += R.__VgAt[i]; hn[i] += R.__VgAn[i]; }',
                  '    nagain++; nbad += memcmp(R.__VgPorts() + n, re.data() + (R.__VgPorts() + n - (char*)&R), R.__VgArea - n) != 0;   // (the ports: already those of the next eval)',
                  '    memcpy((void*)&R, re.data(), re.size()); }',
                  '  // which variables have changed in this cycle of the windows that count changes: one bit per cycle',
                  '  std::vector<uint64_t> cb; std::vector<uint32_t> cn;',
                  '  static int64_t trBits() { return (trn + 1) / 4 * trl; }',
                  '  void trCycles(int64_t w) {',
                  '    const auto& R = *top.rootp; const size_t n = std::size(R.__VgCh), m = (trBits() + 63) / 64;',
                  '    cn.resize(n); cb.resize(n * m); const int64_t b = w / 4 * trl + (t / (2 * r[0]) - trs) % trp;',
                  '    for (size_t i = 0; i < n; i++) if (cn[i] != R.__VgCh[i]) { cn[i] = R.__VgCh[i]; cb[i * m + b / 64] |= 1ull << (b % 64); } }'] if gt else ['  void trLog(int64_t, char) {}']) + \
                ['  void trEv(int k) {',
                  '    const uint64_t b_ = __rdtsc(); trw = trf.empty() ? -1 : trWin(t / (2 * r[0])); trLog(trw, ' + ("char(2 * top.rootp->__VgAsk)" if gt else "0") + ');',
                  '    const int64_t trw_ = trw; const int w_ = trw < 0 ? -1 : trw % 4; const bool on = w_ == 0; if (!on) trw = -1;'] + \
                ([f'    uint64_t bm[{max(1, nw)}] = {{}}; top.rootp->__VgTr = bm; top.rootp->__VgTime = on ? 2 : w_ == 1; top.rootp->__VgRt = w_ == 2; top.rootp->__VgIn = 0;'] if gt else []) + \
                ['    const uint64_t a_ = __rdtsc(); top.eval(); const uint64_t d_ = __rdtsc() - a_;' + (' if (w_ == 2) trCycles(trw_);' if gt else ''),
                 '    if (on) { tb.push_back(t); tb.push_back(k | ' + ("lvl[ph]" if len(lvl) > len(levels) + 1 else "ph") + ' << 8); tb.push_back(d_); ' +
                 f'tb.push_back({"top.rootp->__VgIn" if gt else "0"}); tb.push_back(chg.size());',
                 f'      tb.push_back({2 * nw if gt else 0}); tb.insert(tb.end(), chg.begin(), chg.end());'] + \
                ([f'      tb.insert(tb.end(), (uint32_t*)bm, (uint32_t*)(bm + {nw}));'] if gt else []) + \
                ['    }', '    chg.clear(); if (on) trc += __rdtsc() - b_; }',
                 '  void trDump(int p) override {',
                 *(['    if (nbad) fprintf(stderr, "partition %d: %d of %d windows ended in another state when run again\\n", p, nbad, nagain);'] if gt else []),
                 '    FILE* f = fopen((trf + "." + std::to_string(p)).c_str(), "wb"); if (!f) return;'] + \
                (['    const auto& R = *top.rootp; const uint32_t ns = std::size(R.__VgAt), nr = std::size(R.__VgCh); fwrite(&ns, 4, 1, f); fwrite(&nr, 4, 1, f);',
                  '    fwrite(R.__VgAt, 8, ns, f); fwrite(R.__VgAn, 4, ns, f); ht.resize(ns); hn.resize(ns);',
                  '    fwrite(ht.data(), 8, ns, f); fwrite(hn.data(), 4, ns, f); fwrite(R.__VgCh, 4, nr, f);',
                  '    const uint32_t nb = trBits(); cb.resize(size_t(nr) * ((nb + 63) / 64)); fwrite(&nb, 4, 1, f); fwrite(cb.data(), 8, cb.size(), f);']
                 if gt else ['    const uint32_t ns[3] = {0, 0, 0}; fwrite(ns, 4, 3, f);']) + \
                ['    const uint64_t h_[4] = {stc, stn, trc, 0}; fwrite(h_, 8, 4, f);',
                 '    fwrite(tb.data(), 4, tb.size(), f); fclose(f); }']
        # init: constants, the start values of the other partitions (before the first eval: a clock that is high from the
        # start has no edge then), settle, publish c = -1
        L.append(f'  S{p}() {{ sync();')
        L.append(f'    imsg.assign({len(ins)}, 0); ichg.assign({len(ins)}, 0); ich = {{{", ".join(str(ci) for ci, _ in ins)}}};')
        for i, _ in enumerate(ins):
            L.append(f'    lh[{i}] = -2;')
        for r in consts:
            for lo in range(0, r[3], 64):
                n = min(64, r[3] - lo)
                L.append(f'    wr(top.{pn_(r[1])}, {r[2] + lo}, {n}, {"~0ull" if r[4] else "0"});')
        if self.cls[p] in getattr(self, "gated", ()):
            L.append(f'    top.rootp->__VgOn = {"ngOn(%d) ? 4 : 0" % p if self.trace else "ngOn(%d)" % p}; top.rootp->__VgStat = getenv("HDLPDES_FNSTAT") != nullptr;')
        L += [f'    apply{i}(chan[{ci}].first.data(), -1);' for i, (ci, _) in enumerate(ins)]
        L.append('    top.eval();')
        ens = [(pn_(r[1]), r[2] + lo, min(64, r[3] - lo)) for r in self.pin[p] if r[0] == "bnd" and r[4] in self.latchens[p] for lo in range(0, r[3], 64)]
        L += [f'    en0[{k}] = rd(top.{a}, {b}, {n});' for k, (a, b, n) in enumerate(ens)]
        for j, (ci, ch) in enumerate(outs):
            L.append(f'    publish{j}(-1);')
        if opt:
            L.append('    optInit();')
        if self.trace:
            L.append('    chg.clear();')
        L.append('  }')
        if ens:
            L.append(f'  uint64_t en0[{len(ens)}]; bool on0 = true;   // enables of latches before the reset')
        # (settled first: a gated model may have put off logic)
        L += ['#ifdef HDLPDES_STATE', f'  void state(FILE* f) override {{ top.eval(); V{self.cls[p]}_state(top.rootp, f); }}', '#endif']
        if opt:
            L.append('  void optStats(uint64_t& a, uint64_t& b, uint64_t& c) override { a = nspec; b = nroll; c = npred; }')
        if self.cls[p] in getattr(self, "gated", ()):
            # Evals of the phases without clocked logic settle only what their outputs need (see _asks). owes: was
            # something put off that is needed now?
            L.append(f'  bool owes(uint32_t a) const {{ return V{self.cls[p]}___024root___ng_owes(top.rootp, a); }}')
            # ... for the ports that are published after the other evals: what they need of the logic behind registers has run
            # with the registers (Model.back in tools/regroup.py), so only an eval of a phase can have put it off
            L.append(f'  bool owesOut() const {{ return top.rootp->__VgOpen > 1 && owes({self.ask[p, None]}); }}')
            L.append('  uint64_t ngRuns() override { return top.rootp->__VgRuns; }')
            L.append(f'  void ngDump(FILE* f) override {{ V{self.cls[p]}___024root___ng_dump(top.rootp, f); }}')
            L.append('  void ngClear() override { auto& R = *top.rootp; if (!R.__VgStat) return; R.__VgSmp = 0; R.__VgAe = 0;')
            L.append('    for (auto& x : R.__VgSum) x = 0; for (auto& x : R.__VgAt) x = 0; for (auto& x : R.__VgAn) x = 0; }')
        # publish
        size = {cs: n for _, ch in ins + outs for cs, _, n in ch["blocks"]}
        L += [f'  uint64_t bo{b}[{size[cs]}] = {{}}, boe{b} = ~0ull;   // ... of what channels {", ".join(map(str, cs))} send' for b, cs in enumerate(blocks["o"])]
        for j, (ci, ch) in enumerate(outs):
            nw_ = max(1, (ch["bits"] + 63) // 64)
            if opt:
                L += [f'  void publish{j}(int64_t c) {{',
                      f'    const bool dup_ = c >= 0 && c <= pubhi[{j}];',
                      f'    uint64_t tmp_[3 + {nw_}]; uint64_t* s = (spec || dup_) ? tmp_ : chan[{ci}].slot(pr[{j}]);',
                      f'    s[0] = (uint64_t)c; s[1] = (uint64_t)nxt{ci}(c); uint64_t* w = s + 3;']
            else:
                # every word is put together in a register and compared with the previous message's; a message whose
                # values equal the previous one's says so and carries none (most do not change from cycle to cycle)
                pieces = collections.defaultdict(list)
                for pn in ch["ports"]:
                    off, wdt = ch["layout"][pn]
                    lo = 0
                    while lo < wdt:                # (a piece ends at a message word or after 64 bits of the port)
                        o = off + lo
                        n = min(64 - (o & 63), wdt - lo)
                        x = f"rdc<{lo}, {n}>(R.{pn_(pn)})"
                        pieces[o >> 6].append(f"{x} << {o & 63}" if o & 63 else x)
                        lo += n
                L += [f'  void publish{j}(int64_t c) {{', '    const auto& R = ports(*top.rootp); uint64_t df = 0;']
                mem = parts("o", j, ch)
                for w0, n, a, b in mem:                # (without an eval since the last time nothing can have changed)
                    e_ = f"le{b}" if a.startswith("last") else f"boe{b}"
                    L.append(f'    if ({e_} != nev) {{ {e_} = nev;')
                    L += [f'      {{ const uint64_t a = {" | ".join(pieces[k_])}; df |= a ^ {a}[{k_ - w0}]; {a}[{k_ - w0}] = a; }}' for k_ in range(w0, w0 + n)]
                    L.append('    }')
                if ci not in self._lookahead():
                    L.append('    if (sums && c >= 0) { sum = (sum ^ (uint64_t)c) * 0x9e3779b97f4a7c15ull; ' +
                             " ".join(f'for (const uint64_t x : {a}) sum = ((sum ^ x) * 0x9e3779b97f4a7c15ull) ^ (sum >> 32);' for _, _, a, _ in mem) + ' }')
                L += [f'    uint64_t* s = chan[{ci}].slot(pr[{j}]); const bool d = c < 0 || df != 0;',
                      f'    s[0] = (uint64_t)c; s[1] = (uint64_t)(c == t ? {nxt(ci)} : nxt{ci}(c)); s[2] = d;',
                      f'    {"" if nw_ <= 4 or ch["blocks"] and (self.records or self.played) else "if (d) "}{{ ' + " ".join(f"memcpy(s + {3 + w0}, {a}, {8 * n});" for w0, n, a, _ in mem) + ' }',   # (up to 4 words: the same cache line)
                      *([f'    if ({"" if ch["blocks"] else "d && "}!recf.empty()) rec({ci}, s, {nw_});'] if self.records and ch["src"] != ch["dst"] else []),
                      f'    chan[{ci}].pub(pr[{j}]++);', '  }',
                      *([f'  uint64_t last{j}[{ch["own"]}] = {{}}, le{j} = ~0ull;   // the last values sent, and after which eval they were read'] if ch["own"] else [])]
                continue
            for pn in ch["ports"]:
                off, wdt = ch["layout"][pn]
                for lo in range(0, wdt, 64):
                    n = min(64, wdt - lo)
                    L.append(f'    put(w, {off + lo}, {n}, rd(top.{pn_(pn)}, {lo}, {n}));')
            nw = max(1, (ch["bits"] + 63) // 64)
            L += [f'    const bool d = c < 0 || memcmp(w, last{j}, {8 * nw}) != 0;',
                  f'    s[2] = d; if (d) memcpy(last{j}, w, {8 * nw});',
                  f'    if (dup_) return;   // already published before a rollback (identical: inputs confirmed)',
                  f'    if (spec) {{ sbuf.push_back({j}); sbuf.push_back(bev.size()); sbuf.insert(sbuf.end(), s, s + 3 + {nw}); return; }}',
                  f'    if (c > pubhi[{j}]) pubhi[{j}] = c;',
                  f'    chan[{ci}].pub(pr[{j}]++);', '  }',
                  f'  uint64_t last{j}[{nw}] = {{}};']
        la = {} if opt else {ci: v for ci, v in self._lookahead().items() if ch_src_is(ci, p)}
        for j, (ci, ch) in enumerate(outs):
            if ci not in la:
                continue
            Lk, _, fm = la[ci]
            nw = max(1, (ch["bits"] + 63) // 64)
            L += [f'  int64_t lpub{j} = -1;',
                  f'  void publishAt{j}(int64_t c, int k) {{   // the values of k cycles ahead',
                  f'    uint64_t* s = chan[{ci}].slot(pr[{j}]);',
                  f'    s[0] = (uint64_t)c; s[1] = (uint64_t)nxt{ci}(c); uint64_t* w = s + 3; memset(w, 0, {8 * nw});',
                  '    switch (k) {']
            for k in range(1, Lk):
                L.append(f'      case {k}:')
                for pn in ch["ports"]:
                    off, wdt = ch["layout"][pn]
                    for b in range(wdt):
                        spn, sb = fm[(pn, b)][k - 1]
                        L.append(f'        put(w, {off + b}, 1, rd(top.{pn_(spn)}, {sb}, 1));')
                L.append('        break;')
            L += ['    }',
                  f'    const bool d = memcmp(w, last{j}, {8 * nw}) != 0;',
                  f'    s[2] = d; if (d) memcpy(last{j}, w, {8 * nw});',
                  f'    chan[{ci}].pub(pr[{j}]++); le{j} = ~0ull;', '  }']
        resets = set() if opt else self._asyncports(mn)
        if resets & {r[1] for r in self.pin[p] if r[0] == "bnd"}:
            # A reset from another partition sets no phase: outputs do not wait for it (see _trace). While the design
            # starts, everything is held in reset anyway. When one is asserted later, the outputs that follow it have been
            # published for that time already: the others see the change one clock edge late. late counts such messages
            L += ['  bool rch = false;', '  uint64_t differs() const {', '    const auto& R = ports(*top.rootp); uint64_t n = 0;']
            for j, (ci, ch) in enumerate(outs):
                pieces, mask = collections.defaultdict(list), collections.defaultdict(int)
                for pn in ch["ports"] if ci not in self._lookahead() else ():
                    off, wdt = ch["layout"][pn]
                    lo = 0
                    while lo < wdt and (p, pn) not in self.early:
                        o = off + lo
                        n = min(64 - (o & 63), wdt - lo)
                        pieces[o >> 6].append(f"rdc<{lo}, {n}>(R.{pn_(pn)}) << {o & 63}")
                        mask[o >> 6] |= ((1 << n) - 1) << (o & 63)
                        lo += n
                L += [f'    n += (({" | ".join(xs)}) ^ {kept("o", j, ch, k_)}) & {mask[k_]:#x}ull ? 1 : 0;' for k_, xs in sorted(pieces.items())]
            L += ['    return n; }']
        else:
            resets = set()
        # apply
        L += [f'  uint64_t bi{b}[{size[cs]}] = {{}}; bool biv{b} = false;   // the last of what channels {", ".join(map(str, cs))} bring' for b, cs in enumerate(blocks["i"])]
        for i, (ci, ch) in enumerate(ins):
            nw = max(1, (ch["bits"] + 63) // 64)
            runs = collections.defaultdict(list)             # message words -> assignments that read them
            both = []                                        # to resets

            def old(cs):
                # (messages are not taken in the order of time across channels: a later version of these values may be here already)
                return " || ".join(f"at{k} >{'=' if k > i else ''} mt" for k in sorted(iidx[c] for c in cs if c != ci))
            for ri, r in enumerate(self.pin[p]):
                if r[0] not in ("bnd", "early") or r[4][0] != ch["src"] or r[4][1] not in ch["layout"]:
                    continue
                note = f" chg.push_back({ri});" if self.trace else ""
                spn, slo = r[4][1], r[5]
                off = ch["layout"][spn][0] + slo
                for lo in range(0, r[3], 64):
                    n = min(64, r[3] - lo)
                    if r[1] in resets:
                        g = old(next((cs for cs, w0, nb in ch["blocks"] if w0 <= off >> 6 < w0 + nb), ()))
                        both.append(('    ' + f'if (!({g}))' if g else '   ') + f' {{ const uint64_t v = get(w, {off + lo}, {n}); if (rd(R.{pn_(r[1])}, {r[2] + lo}, {n}) != v) '
                                    f'{{ wr(R.{pn_(r[1])}, {r[2] + lo}, {n}, v); c = true; rch = true;{note} }} }}')
                        continue
                    runs[((off + lo) >> 6, (off + lo + n - 1) >> 6)].append(
                        f'v = get(w, {off + lo}, {n}); if (rd(R.{pn_(r[1])}, {r[2] + lo}, {n}) != v) '
                        f'{{ wr(R.{pn_(r[1])}, {r[2] + lo}, {n}, v); c = true;{note} }}' if opt or self.trace else
                        f'wrc<{r[2] + lo}, {n}, {self.width[(p, r[1])]}>(R.{pn_(r[1])}, get(w, {off + lo}, {n}));')
            if both or ch["blocks"]:
                # (a changed word means that a signal changed: no need to look which)
                L += [f'  int64_t at{i} = INT64_MIN;   // the time of the last message applied, and its words'] + \
                    ([f'  uint64_t li{i}[{ch["own"]}] = {{}}; bool lv{i} = false;'] if ch["own"] else []) + \
                    [f'  bool apply{i}(const uint64_t* w, int64_t mt) {{', '    auto& R = ports(*top.rootp); bool c = false;' + (' uint64_t v;' if self.trace else '')] + both
                for w0, nb, a, b in parts("i", i, ch):
                    seen_ = f"lv{i}" if a == f"li{i}" else f"biv{b}"
                    g = old(next((cs for cs, w, _ in ch["blocks"] if w == w0), ()) if a != f"li{i}" else ())
                    L.append('    ' + (f'if (!({g})) ' if g else '') + f'{{ const bool all = !{seen_}; {seen_} = true;')
                    for (a_, b_), xs in sorted(runs.items()):
                        if w0 <= a_ < w0 + nb:
                            L.append(f'      if (all || w[{a_}] != {a}[{a_ - w0}]' + (f' || w[{b_}] != {a}[{b_ - w0}]' if b_ != a_ else '') + ') {')
                            L += ['        ' + x for x in xs] + ([] if self.trace else ['        c = true;']) + ['      }']
                    L.append(f'      memcpy({a}, w + {w0}, {8 * nb}); }}')
                L += [f'    at{i} = mt;', '    return c;', '  }']
                continue
            if not (opt or self.trace):
                if nw == 1:
                    L += [f'  bool apply{i}(const uint64_t* w, int64_t = 0) {{', '    auto& R = ports(*top.rootp);'] + ['    ' + x for xs in runs.values() for x in xs] + ['    return true;', '  }']
                    continue
                L += [f'  uint64_t li{i}[{nw}] = {{}}; bool lv{i} = false;   // the last message applied',
                      f'  bool apply{i}(const uint64_t* w, int64_t = 0) {{', f'    auto& R = ports(*top.rootp); const bool all = !lv{i}; bool c = all; lv{i} = true;']
                for (a_, b_), xs in sorted(runs.items()):
                    L.append(f'    if (all || w[{a_}] != li{i}[{a_}]' + (f' || w[{b_}] != li{i}[{b_}]' if b_ != a_ else '') + ') {')
                    L += ['      ' + x for x in xs] + ['      c = true;', '    }']
                L += [f'    memcpy(li{i}, w, {8 * nw});', '    return c;', '  }']
                continue
            if opt or nw == 1:                               # (a rollback would have to restore the words)
                L += [f'  bool apply{i}(const uint64_t* w, int64_t = 0) {{', '    auto& R = ports(*top.rootp); bool c = false; uint64_t v;']
                L += ['    ' + x for xs in runs.values() for x in xs] + ['    return c;', '  }']
                continue
            L += [f'  uint64_t li{i}[{nw}] = {{}}; bool lv{i} = false;   // the last message applied',
                  f'  bool apply{i}(const uint64_t* w, int64_t = 0) {{', f'    auto& R = ports(*top.rootp); bool c = false; uint64_t v; const bool all = !lv{i}; lv{i} = true;']
            for (a_, b_), xs in sorted(runs.items()):
                L.append(f'    if (all || w[{a_}] != li{i}[{a_}]' + (f' || w[{b_}] != li{i}[{b_}]' if b_ != a_ else '') + ') {')
                L += ['      ' + x for x in xs] + ['    }']
            L += [f'    memcpy(li{i}, w, {8 * nw});', '    return c;', '  }']
        # checkpoint cost probe (optimism feasibility): copy the model's whole state out
        # and back (the same bytes, so the model is unchanged)
        L += ['  void ckpt(uint64_t& bytes, double& save, double& restore) override {',
              '    auto* r = top.rootp; bytes = sizeof(*r); std::vector<char> b(bytes); const int N = 200;',
              '    uint64_t a = __rdtsc(); for (int i = 0; i < N; i++) { memcpy(b.data(), (void*)r, bytes); __asm__ volatile("" ::: "memory"); }',
              '    save = double(__rdtsc() - a) / N; a = __rdtsc();',
              '    for (int i = 0; i < N; i++) { memcpy((void*)r, b.data(), bytes); __asm__ volatile("" ::: "memory"); }',
              '    restore = double(__rdtsc() - a) / N; }']
        L += ['  bool step() override {', '    bool prog = false;']
        if opt:
            L += ['    if (spec) { const int r_ = specCheck(); if (r_ < 0) return true; if (r_ > 0) commit(); }']
        L += ['    while (t < T) {'] + (['      if (ph == 0) drain();'] if CHECK and not opt else [])
        if opt:
            L += ['      if (spec) { const int r_ = specCheck(); if (r_ < 0) return true;',
                  '        if (r_ > 0) commit(); else if (t >= ts + specD) return prog; }']

        def poll(i, upto, ind):
            """Apply input i's messages with c < t (upto False) or c <= t (True); return
            from step() if the channel's horizon does not yet cover that."""
            ci = ins[i][0]
            lt = "<=" if upto else "<"
            brk = ">" if upto else ">="
            if opt and ins[i][1]["bits"] <= 64 and i < 64:
                bound = "t + 1" if upto else "t"
                return [f'{ind}if (lh[{i}] {lt} t) {{ Chan& C = chan[{ci}]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
                        f'{ind}  const uint64_t c0 = cur[{i}];',
                        f'{ind}  while (cur[{i}] < pp) {{ const uint64_t* s = C.slot(cur[{i}]);',
                        f'{ind}    const bool pr_ = pqh[{i}] < pq[{i}].size();',
                        f'{ind}    if (!pr_ && (int64_t)s[0] {brk} t) break;',
                        f'{ind}    const uint64_t ew = s[2] ? s[3] : effw[{i}];',
                        f'{ind}    if (pr_) {{ const auto& f = pq[{i}][pqh[{i}]]; if (f[0] != (int64_t)s[0] || (uint64_t)f[2] != ew) {{ rollback({i}); return true; }}',
                        f'{ind}      pqh[{i}]++; if (pqh[{i}] >= pq[{i}].size()) {{ pq[{i}].clear(); pqh[{i}] = 0; }} }}',
                        f'{ind}    else {{ if (spec && s[2] && (int64_t)s[0] < B[{i}]) {{ rollback({i}); return true; }}',
                        f'{ind}      {{ const bool c_ = s[2] && apply{i}(s + 3, (int64_t)s[0]); pend |= c_; if (prof) {{ imsg[{i}]++; ichg[{i}] += c_; }} }} lh[{i}] = (int64_t)s[1]; }}',
                        f'{ind}    effw[{i}] = ew; alh[{i}] = (int64_t)s[1]; hist({i}, (int64_t)s[0], (int64_t)s[1], ew); cmsg[{i}]++; cchg[{i}] += s[2] != 0; cur[{i}]++; }}',
                        f'{ind}  if (!spec && cur[{i}] != c0) C.cons.store(cur[{i}], std::memory_order_release);',
                        f'{ind}  if (lh[{i}] {lt} t) {{ if (!trySpec({i}, {bound})) return prog; }} }}']
            if opt:
                bound = "t + 1" if upto else "t"
                return [f'{ind}if (lh[{i}] {lt} t) {{ Chan& C = chan[{ci}]; const uint64_t pp = C.prod.load(std::memory_order_acquire);',
                        f'{ind}  const uint64_t c0 = cur[{i}];',
                        f'{ind}  while (cur[{i}] < pp) {{ const uint64_t* s = C.slot(cur[{i}]);',
                        f'{ind}    if ((int64_t)s[0] {brk} t) break;',
                        f'{ind}    if (spec && s[2] && (int64_t)s[0] < B[{i}]) {{ rollback({i}); return true; }}',
                        f'{ind}    cmsg[{i}]++; cchg[{i}] += s[2] != 0; alh[{i}] = (int64_t)s[1];',
                        f'{ind}    {{ const bool c_ = s[2] && apply{i}(s + 3, (int64_t)s[0]); pend |= c_; if (prof) {{ imsg[{i}]++; ichg[{i}] += c_; }} }} lh[{i}] = (int64_t)s[1]; cur[{i}]++; }}',
                        f'{ind}  if (!spec && cur[{i}] != c0) C.cons.store(cur[{i}], std::memory_order_release);',
                        f'{ind}  if (lh[{i}] {lt} t) {{ if (!trySpec({i}, {bound})) return prog; }} }}']
            return [f'{ind}if (lh[{i}] {lt} t) {{ Chan& C = chan[{ci}]; const uint64_t c0 = cur[{i}];',
                    f'{ind}  while (lh[{i}] {lt} t && C.has(cur[{i}])) {{ const uint64_t* s = C.slot(cur[{i}]);',
                    f'{ind}    if ((int64_t)s[0] {brk} t) break;',
                    f'{ind}    {{ const bool c_ = s[2] && apply{i}(s + 3, (int64_t)s[0]); pend |= c_; if (prof) {{ imsg[{i}]++; ichg[{i}] += c_; }} }} lh[{i}] = (int64_t)s[1]; cur[{i}]++; }}',
                    f'{ind}  if (cur[{i}] != c0) C.cons.store(cur[{i}], std::memory_order_release);',
                    f'{ind}  if (lh[{i}] {lt} t) {{ why = {i}; return prog; }} }}']

        def active(P):
            x = extra[P]
            return chg([ci for _, ci, _ in x["outs"]] + x["ck"] + x["latch"])

        def onward(cis, ind):
            "In a connected run, what was just sent to other dies goes there before the next eval."
            far = [ci for ci in cis if self.chans[ci]["dst"] in self.played]
            return [f'{ind}if (live && ({chg(far)})) {{ bool all_; serve(all_, true); }}'] if far else []

        def data(late, flag):
            "The data inputs of the clocks that fall now (late: those that change after all clock events, see _late_inputs)."
            bydom, out = collections.defaultdict(list), []
            for rr in pis:
                if (rr[4] in self.latein) == late:
                    bydom[self.dom[rr[4]]].append(rr)
            for dmn, rs in sorted(bydom.items()):
                out.append(f'      if (ev & {2 << (2 * dmn):#x}ull) {{')
                out.append(f'        const uint64_t cyc = dv(t, {dmn}) >> 1;')
                for rr in rs:
                    b0 = self.base[rr[4]] + rr[5]
                    for lo in range(0, rr[3], 64):
                        n = min(64, rr[3] - lo)
                        at, m = f"top.{pn_(rr[1])}, {rr[2] + lo}, {n}", sum(1 << i for i in range(n) if rr[2] + lo + i in arst.get(rr[1], ()))
                        out.append(f'        {{ const uint64_t v = bits({b0 + lo}, {n}, cyc); if ((rd({at}) ^ v) & {m:#x}ull) arst = true; wr({at}, v); }}' if m else
                                   f'        wr({at}, bits({b0 + lo}, {n}, cyc));')
                out += [f'        {flag} = true;', '      }']
            return out

        def release(flag):
            "The reset."
            out = []
            for rr in rst:
                out += ['      if (ev & 2) {',
                        f'        const int rv = t < rstT ? {self.reset[1]} : {1 - self.reset[1]};',
                        f'        if (rv != rstv) {{ wr(top.{pn_(rr[1])}, {rr[2]}, 1, (uint64_t)rv); rstv = rv; {flag} = true; }}',
                        '      }']
            return out
        laterst = bool(rst) and self.reset[0] in self.latein
        lastin = data(True, "pend") + (release("pend") if laterst else [])
        # the first phase after all clocks' events
        latest = next((li for li, P in enumerate(levels) if P[0] >= min(self.latein.values(), default=1 << 30)), len(levels))
        ask = self.ask if self.cls[p] in getattr(self, "gated", ()) else {}
        owes = " || owesOut()" if ask else ""
        settle = "while (pend || owes(0))" if ask else "if (pend)"
        settle += " { EV(2); pend = false; }"
        opens, pins = p in self.openlatch, p in self.pinck
        closing = []
        if pins or opens and self.openlatch[p][0]:           # data inputs close latches, or make clock edges: first the clocks' events
            falls = sum(2 << (2 * c) for c in {self.dom[r[4]] for r in pis} | ({0} if rst else set()))
            closing = [f'      if (ev & {falls:#x}ull) {{ {settle} }}']
        lastin = closing + lastin + ([f"      {settle}"] if pins else []) if lastin else lastin
        at = 1                                               # the state of the phase (one more before each with an enable that closes a latch)
        for li, P in enumerate(levels):
            x = extra[P]
            need = sched[P]
            if closers & set(need):
                L += [f'      if (ph == {at}) {{', f'        if ({active(P)}) {{ {settle} }}', f'        ph = {at + 1};', '      }']
                at += 1
            L.append(f'      if (ph == {at}) {{')
            at += 1
            if li == latest:
                L += lastin
            L.append(f'        if ({active(P)}) {{')
            for i in need:
                L += poll(i, True, '          ')
            if (p, P) in ask:
                L.append(f'          if (pend || owes({ask[p, P]})) {{ top.rootp->__VgAsk = {ask[p, P]}; EV(1); top.rootp->__VgAsk = 0; pend = false; }}')
            else:
                L.append(f'          if (pend{owes}) {{ EV(1); pend = false; }}')
            for j, ci, ch in x["outs"]:
                L.append(f'          if ({chg([ci])}) publish{j}(t);')
            L += onward([ci for _, ci, _ in x["outs"]], '          ') + ['        }']
            if li + 1 < len(levels):
                L += [f'        ph = {at}; prog = true; continue;', '      }']
            else:
                L += (lastin if latest == len(levels) else []) + ['        ph = 0; tick(); prog = true; continue;', '      }']
        cond = chg([ci for ci, _ in outs] + sorted(set(ckin) | set(latchin)) + [ci for ci, ch in ins if ch["phase"] < Z],
                   sum(3 << (2 * c) for c in ev))
        self.stepmask[p] = self._evmask([ci for ci, _ in outs] + sorted(set(ckin) | set(latchin)))[0] | sum(3 << (2 * c) for c in ev)
        L.append(f'      if (!({cond}) && !(dump && (ev & 3))) {{ tick(); continue; }}')
        for i, (ci, ch) in enumerate(ins):
            # (messages arrive in time order and the last one received says the channel
            # cannot change before lh: with lh >= t, nothing with c < t is outstanding)
            if ch["phase"] >= Z and ci in defer:
                L.append(f'      if ({rising}) {{')
                L += poll(i, False, '        ')
                L.append('      }')
            elif ch["phase"] >= Z:
                L += poll(i, False, '      ')
        for j, (ci, ch) in enumerate(outs):
            # the consumer's position is re-read only when the ring looks full
            L.append(f'      if (pr[{j}] - cc[{j}] >= chan[{ci}].nr && ({chg([ci])}) && pr[{j}] - (cc[{j}] = chan[{ci}].cons.load(std::memory_order_acquire)) >= chan[{ci}].nr) {{ why = ~{j}; return prog; }}')
        if resets:
            L.append(f'      if (rch) {{ {settle} if (t > rstT) late += differs(); rch = false; }}')
        if arst:
            L.append(f'      {settle}' if opt else f'      if (arst) {{ {settle} arst = false; }}')
        if ens:
            L.append('      if (on0 && t > 0) { on0 = false; ' + " ".join(f"shut0 += rd(top.{a}, {b}, {n}) != en0[{k}];" for k, (a, b, n) in enumerate(ens)) + ' }')
        # Evals: Verilator settles input changes before it processes a clock edge in the
        # same eval(), so boundary values (published before t) and, when nothing is
        # falling-edge sensitive, this time's primary-input changes share the clock-edge
        # eval. Inputs that change without a local clock edge stay pending until the next
        # eval, unless outputs must be published now.
        L += [f'      if (dump && (ev & 1) && rect != t) {{ {settle} record(); rect = t; }}']
        # Latches see their data before anything of this time step can close them (see _latch_inputs). The reset changes at two
        # times only, and with it whatever has an asynchronous one: then for all latches, and before anything samples a register
        # that it has set (a memory's write port has no reset, say)
        if opens:
            L.append(f'      {settle}')
        elif self._haslatch(mn) or any(r[1] in self._asyncports(mn) for r in rst):
            L.append(f'      if (const int n_ = (t > 0) + (t > rstT); n_ != nrst) {{ nrst = n_; {settle} }}')
        L += ['      bool e = false, d = false, up = false;']
        # inputs of a phase below (0, 0), gated clocks, are needed at t itself, in the
        # same eval() as the primary clocks' edges (after the outputs are recorded)
        for i, (ci, ch) in enumerate(ins):
            if ch["phase"] < Z:
                L += poll(i, True, '      ')
        if clocks and not opt:
            ck = pn_(clocks[0][1])
            L += ['      if (ckt && (ev & 1) && ((t / r[0]) / 2) % ckt == 0) {',
                  '        std::vector<char> b_(sizeof(*top.rootp)); memcpy(b_.data(), (void*)top.rootp, b_.size());',
                  f'        const auto c0_ = top.{ck};',
                  f'        for (int k_ = 0; k_ < 3; k_++) {{ top.{ck} = 1; top.eval(); top.{ck} = 0; top.eval(); }}',
                  f'        if (!getenv("HDLPDES_CKPT_NORESTORE")) memcpy((void*)top.rootp, b_.data(), b_.size()); (void)c0_;',
                  '      }']
        for c, pn in clocks:
            cidx = self.clocks.index(c)
            L.append(f'      if (ev & {3 << (2 * cidx):#x}ull) {{ const bool u_ = ev & {1 << (2 * cidx):#x}ull; top.{pn_(pn)} = u_; e = true; up |= u_; }}')
        inp = ([] if laterst else release("d")) + data(False, "d")
        if lastin:
            # (the run starts with the reset and all data inputs changing together: what the reset sets off finds the inputs there)
            inp += ["      if (t == 0) {"] + (release("d") if laterst else []) + data(True, "d") + ["      }"]
        inp = closing + inp + ([f"      if (d) {{ pend = true; d = false; {settle} }}"] if pins else [])
        skip = getattr(self, "skipfall", {}).get(p)
        if p in self.negedge or opens or pins:
            L += ['      if (e) { if (up) EV(0); else EV(3); pend = false; }'] + inp
        else:
            # primary inputs change after the clock edges of their time (flops firing at
            # that time sample the old values); with only falling edges and no falling-edge
            # logic nothing fires, and the input changes can share that eval
            L += ['      if (up) { EV(0); pend = false; }'] + inp
            if skip:
                # nothing changed but the clocks falling: update the clocks' previous values
                # instead of running eval() (see _skip_fall)
                L += ['      if (e && !up && !pend && !d) {'] + \
                    (['        trLog(trf.empty() ? -1 : trWin(t / (2 * r[0])), 1); trFall();'] if self.trace else
                     [f'        top.rootp->__Vtrigprevexpr___TOP__{v} = top.{c};' for v, c in skip]) + \
                    ['      } else if (e && !up) { EV(3); pend = d = false; }']
            else:
                L += ['      if (e && !up) { EV(3); pend = d = false; }']
        L.append('      if (d) pend = true;')
        if rst and self._haslatch(mn):
            # (a latch that the reset closes here does so before registers of other partitions, which it sets too, change its data)
            L.append(f'      if (t == 0) {{ {settle} }}')
        if plain:
            now = chg([ci for _, ci, _ in plain])
            L.append(f'      if ((pend || owesOut()) && ({now})) {{ top.rootp->__VgAsk = {ask[p, None]}; EV(2); top.rootp->__VgAsk = 0; pend = false; }}'
                     if ask else f'      if (pend && ({now})) {{ EV(2); pend = false; }}')
        for j, ci, ch in plain:
            if ci in la:
                Lk, ck_, _ = la[ci]
                # once reset has settled, publish up to Lk-1 cycles ahead (each time once, in
                # time order); the ring-full check above covers the current message only
                L += [f'      if ({chg([ci])}) {{',
                      f'        const int64_t P_ = 2 * r[{ck_}], a0_ = rst0 * 2 * r[0] + {Lk + 1} * P_;',
                      f'        for (int k_ = 0; k_ < (t >= a0_ ? {Lk} : 1); k_++) {{ const int64_t c_ = t + k_ * P_;',
                      f'          if (c_ <= lpub{j} || c_ >= T) continue;',
                      f'          if (k_ > 0 && pr[{j}] - chan[{ci}].cons.load(std::memory_order_acquire) >= chan[{ci}].nr) break;   // ring full: later',
                      f'          if (k_ == 0) publish{j}(c_); else publishAt{j}(c_, k_); lpub{j} = c_; }} }}']
            else:
                L.append(f'      if ({chg([ci])}) publish{j}(t);')
        L += onward([ci for _, ci, _ in plain], '      ')
        if levels:
            L.append('      if (' + " || ".join(active(P) for P in levels) + ') { ph = 1; prog = true; continue; }')
        L += lastin + ['      tick(); prog = true;', '    }']
        if opt:
            L += ['    if (spec) { const int r_ = specCheck(); if (r_ < 0) return true; if (r_ == 0) return prog; commit(); }']
        elif ins:
            # what comes in until the end (a partition without clocks and outputs does nothing else)
            L += ['    prog |= drain();'] + [f'    if (lh[{i}] < t) {{ why = {i}; return prog; }}' for i in range(len(ins))]
        L += ['    done = true; return true;', '  }']
        if not opt:
            # All messages with c < t that are there, from all inputs. While a partition waits for one input, the senders of
            # others can run out of room, and the one it waits for can need them: an idle thread calls this now and then.
            # (Models that check themselves call it all the time, and with the last channels first: the order does not matter.)
            L += ['  bool drain() override {', '    bool any = false;']
            for i, (ci, ch) in list(enumerate(ins))[::-1 if CHECK else 1]:
                L += [f'    if (lh[{i}] < t) {{ Chan& C = chan[{ci}]; const uint64_t c0 = cur[{i}];',
                      f'      while (lh[{i}] < t && C.has(cur[{i}])) {{ const uint64_t* s = C.slot(cur[{i}]);',
                      '        if ((int64_t)s[0] >= t) break;',
                      f'        {{ const bool c_ = s[2] && apply{i}(s + 3, (int64_t)s[0]); pend |= c_; if (prof) {{ imsg[{i}]++; ichg[{i}] += c_; }} }} lh[{i}] = (int64_t)s[1]; cur[{i}]++; }}',
                      f'      if (cur[{i}] != c0) {{ C.cons.store(cur[{i}], std::memory_order_release); any = true; }} }}']
            L += ['    return any; }']
        L += ['  int64_t at() const override { return __atomic_load_n(&t, __ATOMIC_RELAXED); }',
              '  void stuck(int p) const override {',
              f'    static const int from[] = {{{", ".join(str(ch["src"]) for _, ch in ins) or "0"}}}, to[] = {{{", ".join(str(ch["dst"]) for _, ch in outs) or "0"}}};',
              '    fprintf(stderr, "  partition %d, time %lld, phase %d: waits for %s partition %d\\n", p, (long long)t, ph,',
              '      why < 0 ? "room in a channel to" : "a message from", why < 0 ? to[~why] : from[why]); }']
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
    def signal_names(self, p, top=None):
        """A function from the member names of partition p's Verilated model (top: its name, if it does not have it yet) to names that
        are the same in every split of the design: instance path and signal (None: something without a stable name)."""
        top = (top or self.cls[p]) + "__DOT__"
        cells, nets = self.cells[p], self.nets[p]
        ports = {b: pn for (q, pn), b in self.pname.items() if q == p and (q, pn) not in getattr(self, "early", {})}

        def plain(nm):                           # (None: Yosys or cut() made it up. For copied logic: see replicate)
            nm = re.sub(r"\$rep\d+(?=\[|$)", "", nm or "")
            return nm if nm and "$" not in nm else None

        def name(x):
            i = x.find(top)
            if i < 0:
                return plain(ports.get(x))
            pre, x = x[:i], x[i + len(top):]
            m = re.match(r"(__Vcell(?:inp|out)__)?c(\d+)__(DOT__)?", x)
            if m and int(m.group(2)) in cells and (m.group(1) or m.group(3)):
                return pre + (m.group(1) or "") + cells[int(m.group(2))] + "." + x[m.end():].replace("__DOT__", ".")
            nm = plain(ports.get(x) or (nets.get(int(x[1:])) if re.fullmatch(r"n\d+", x) else None))
            return nm and pre + nm
        return name

    def _rates(self, mn, top=None):
        """How often the signals of a partition model (top: its name in Verilator's code, if it is not mn) change, for the change gate: a function from the model's member names
        to {name: changes per cycle, one value per workload}. They come from the spec's "rates" file (JSON {"workloads":
        [name], "rates": {signal name (signal_names): [changes per cycle]}, "cycles": number of recorded cycles, "sets":
        [set of these cycles (hexadecimal, one bit each)], "changed": {signal name: the set in which it changed}}, gzipped),
        which tools/autosplit.py makes from a trace of the unit-level split."""
        if not getattr(self, "ratefile", None):
            return None
        if not hasattr(self, "ratetab"):
            tab = json.loads(gzip.open(self.ratefile).read())
            sets = [int(x, 16) for x in tab.get("sets", ())]
            self.sigtab = tab.get("cycles", 0), {x: sets[i] for x, i in tab.get("changed", {}).items()}
            self.ratetab = tab["rates"]          # (last: other threads of build() take it as the sign that both are there)
        fs = [self.signal_names(p, top) for p in range(self.k) if self.cls[p] == mn]

        def of(names):
            out = {}
            for x in names:
                rs = [self.ratetab[y] for z in (f(x) for f in fs) if z for y in (z if z in self.ratetab else whole_name(z),) if y in self.ratetab]
                if rs:                           # (partitions that share a model: the largest)
                    out[x] = tuple(map(max, zip(*rs)))
            return out

        def changed(names):                      # (number of recorded cycles, {name: those in which it changed, one bit each})
            n, tab = self.sigtab
            out = {}
            for x in names:
                s = 0
                for f in fs:
                    z = f(x)
                    if z:
                        s |= tab.get(z if z in self.ratetab else whole_name(z), 0)
                if s:
                    out[x] = s
            return n, out
        of.changed = changed if self.sigtab[0] else None
        return of

    def _rates_sum(self, mn):
        """A hash of what the table of change rates says about the signals of a partition model, by the numbers that its cells and nets have in
        the partition: the same for the same model in another split of the design, or in another die like this one."""
        if not getattr(self, "ratefile", None):
            return ""
        self._rates(mn)                          # (reads the table)
        tab, (n, sets), out, plain = self.ratetab, self.sigtab, {}, lambda cn: re.sub(r"\$rep\d+$", "", cn)
        if not hasattr(self, "below"):           # (the signals in every instance that is a cell of a partition)
            below = {plain(cn): [] for cs in self.cells.values() for cn in cs.values()}
            for x in tab:
                i = x.find(".")
                while i > 0 and x[:i] not in below:
                    i = x.find(".", i + 1)
                if i > 0:
                    below[x[:i]].append(x)
            self.below = below

        def add(k, x):
            x = x if x in tab else whole_name(x)
            if x in tab:
                r, s = out.get(k, (tab[x], 0))
                out[k] = [*map(max, r, tab[x])], s | sets.get(x, 0)
        for p in range(self.k):
            if self.cls[p] == mn:
                top, name = mn + "__DOT__", self.signal_names(p)
                for x in [*(b for (q, _), b in self.pname.items() if q == p), *(f"{top}n{i}" for i in self.nets[p])]:
                    z = name(x)
                    if z:
                        add(x.replace(top, ""), z)
                for i, cn in self.cells[p].items():
                    cn = plain(cn)
                    for x in self.below.get(cn, ()):
                        add(f"c{i}{x[len(cn):]}", x)
        return hashlib.sha1(json.dumps([n, sorted((k, r, f"{s:x}") for k, (r, s) in out.items())]).encode()).hexdigest()[:16]

    def _gated(self):
        """Partition models built with change gating."""
        out = set()
        for mn in dict.fromkeys(x for x in self.cls.values() if x):
            h = os.path.join(self.dir, f"obj_{mn}", f"V{mn}___024root.h")
            if NBAGATE and os.path.exists(h) and nbagate.MARK in open(h).read():
                out.add(mn)
        return out

    def _ngwords(self, mn):
        "Words of the dirty bitmap of a gated partition model (one bit per function slot)."
        h = open(os.path.join(self.dir, f"obj_{mn}", f"V{mn}___024root.h")).read()
        m = re.search(r"uint64_t __VgDirty\[(\d+)\];", h)
        return int(m.group(1)) if m else 0

    def build(self, program=True):
        """Compiles the partitions and the runtime; returns the program. program=False: only what others need of a split that records (boundary.write)."""
        if self.comb_through:                    # (the runtime would silently drop a dependency)
            sys.exit(f"{self.design} [{os.path.basename(self.dir)}]: not runnable conservatively, combinational cycle "
                     f"between partitions: {self.comb_through[0][2][1]}")
        for e in self.conflicts():               # (before hours of compiling)
            raise e
        if self.records:
            boundary.write(self)
        if not program:
            return None
        # The models have names that say what they are made of (a hash), and lie in MODELS: a partition that another split of the design has too, or a
        # die like this one, is compiled once. self.cls, {partition: its model}, has these names from here on
        names = os.path.join(self.dir, "models.json")
        self.parts = getattr(self, "parts", None) or dict(self.cls)
        self.cls = dict(self.parts)
        if Elaborated.last:
            Elaborated.last.mods = None          # (the compilers need the memory)
        exe = os.path.join(self.dir, "Vsplit")
        rf = getattr(self, "ratefile", None) if NBAGATE else None
        deps = list(self.vfiles.values()) + [os.path.abspath(__file__)] + vr.inputs(self.design) + self.built_in + GATESRC + [rf] * bool(rf) + \
            [boundary.__file__] * (self.records or bool(self.play)) + ([os.path.join(self.play["from"], "crossing.json")] if self.play else [])
        if fresh(exe, deps) and os.path.exists(exe) and os.path.exists(names):
            to = json.load(open(names))
            self.cls = {p: to.get(mn, mn) for p, mn in self.parts.items()}
            self.gated = self._gated()
            return exe
        rsum = hashlib.sha1(open(rf, "rb").read()).hexdigest()[:12] if rf else ""
        self.ask = {}
        plain = {self.unit_of.get(q) for q in self.ungated}
        asks = {mn: self._asks(mn) if NBAGATE else None for mn in self.vfiles}

        made = hashlib.sha1(json.dumps([vr.vinfo()[0], [hashlib.sha1(open(x, "rb").read()).hexdigest() for x in vr.inputs(self.design)]]).encode()).hexdigest()

        def one(mn, vf, jobs):
            """Verilate and compile one partition class; returns (name of the model, its directory, library)."""
            md = os.path.join(self.dir, f"obj_{mn}")
            VTHREADS = max(vthreads(p) for p in range(self.k) if self.cls[p] == mn)
            srcs = [vf] + (vr.sources(self.design) if self.mode == "rtl" else [])
            cmd = [vr.VERILATOR, "--cc", "-O3", "--x-assign", "fast", "--x-initial", "fast", "--noassert",
                   "-Wno-fatal", "-Wno-lint", "-Wno-style", "--top-module", mn, "--Mdir", md,
                   *vr.MODEL_CFLAGS] + (["--threads", str(VTHREADS)] if VTHREADS > 1 else []) + \
                [f"+define+{x}" for x in vr.defines(self.design)] + os.environ.get("HDLPDES_VARGS", "").split() + srcs
            lib, stamp = os.path.join(md, f"V{mn}__ALL.a"), os.path.join(md, "cmd.txt")
            # HDLPDES_ICOGATE=0 disables; Verilator 5.050 and later gate the ico region themselves
            icog = os.environ.get("HDLPDES_ICOGATE", "1" if vr.vversion() < (5, 50) else "0") != "0"
            ng = NBAGATE and VTHREADS == 1 and any(self.cls[p] == mn and p not in plain for p in range(self.k))
            if ng and vr.vversion() >= (5, 50):
                # nbagate needs the logic in functions of their own (5.050+ inlines small ones)
                cmd.insert(cmd.index("-O3") + 1, "-fno-inline-cfuncs")
            def what(rsum):
                return " ".join(cmd + vr.MAKE_OPT) + (" +icogate" if icog else "") + \
                    (" +nbagate:" + hashlib.sha1(b"".join(open(x, "rb").read() for x in GATESRC)).hexdigest()[:12] if ng else "") + \
                    (" +trace6" if self.trace else "") + (" +check" if ng and CHECK else "") + (" +rates:" + rsum if ng and rf else "") + \
                    (" +asks:" + hashlib.sha1(json.dumps(asks[mn]).encode()).hexdigest()[:12] if ng else "") + "\n" + open(vf).read()
            if os.path.exists(lib) and fresh(lib, srcs[1:]) and os.path.exists(stamp) and open(stamp).read() == what(rsum):
                return mn, md, lib               # (built before there was MODELS)
            key = what(self._rates_sum(mn) if ng and rf else "").replace(md, "@D@").replace(vf, "@V@").replace(mn, "@M@").replace(ROOT, "@R@")
            name = "M" + hashlib.sha1(f"{made}\n{key}".encode()).hexdigest()[:16]
            here, home = os.path.join(self.dir, f"obj_{name}"), os.path.join(MODELS, name)
            shutil.rmtree(md, ignore_errors=True)
            os.makedirs(MODELS, exist_ok=True)
            if not os.path.exists(here):
                if os.path.islink(here):
                    os.remove(here)
                os.symlink(home, here)
            if os.path.exists(home):
                return name, here, os.path.join(here, f"V{name}__ALL.a")
            # (in a directory of its own until it is complete: somebody else may be at the same model)
            md, old, to = f"{home}.{ME}", md, {mn: name}
            os.makedirs(md, exist_ok=True)
            open(os.path.join(md, f"{name}.v"), "w").write(open(vf).read().replace(mn, name))
            srcs[0], text = os.path.join(md, f"{name}.v"), f"{made}\n{key}"
            cmd = [os.path.join(md, f"{name}.v") if x == vf else md if x == old else to.get(x, x) for x in cmd]
            try:
                compiled(name, md, cmd, icog, ng, mn, jobs)
                open(os.path.join(md, "cmd.txt"), "w").write(text)
                os.rename(md, home)
            except OSError:
                if not os.path.exists(home):
                    raise
            finally:
                shutil.rmtree(md, ignore_errors=True)
            return name, here, os.path.join(here, f"V{name}__ALL.a")

        def compiled(name, md, cmd, icog, ng, mn, jobs):
            """Verilates the model `name` into the directory md, which has its source, transforms and compiles it. mn: the partition class."""
            vf = os.path.join(md, f"{name}.v")
            text = open(vf).read()

            def clear():
                shutil.rmtree(md)
                os.makedirs(md)
                open(vf, "w").write(text)
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode and "Internal Error" in r.stdout + r.stderr:
                # a Verilator 5.032 internal error in gate optimization (V3Gate) on some
                # partitions of OpenTitan: retry without it
                log(f"{name}: Verilator internal error, retrying with -fno-gate")
                clear()
                i = cmd.index("-O3") + 1                  # (after -O3, which enables it)
                cmd.insert(i, "-fno-gate")
                r = subprocess.run(cmd, capture_output=True, text=True)
            if ng and not r.returncode and re.search(r"\bVl(NbaGeneric|NBACommit)Queue\b", open(os.path.join(md, f"V{name}___024root.h")).read()):
                # A loop of more than 64 rounds assigns a memory. Verilator does not unroll it and queues the assignments, which
                # is slower and keeps the gate out. Unrolled, they mostly become a plain loop again
                clear()
                cmd[1:1] = ["--unroll-count", "1024"]
                r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode:
                sys.exit(f"command failed: {' '.join(cmd)[:300]}\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")
            if icog:                             # change-gated ico region (tools/icogate.py)
                log(f"{name}: " + icogate.transform(md))
            if ng:                               # change-gated logic functions (tools/nbagate.py)
                msg = nbagate.transform(md, count=self.trace, rates=self._rates(mn, name), asks=asks[mn])
                log(f"{name}: " + msg)
                if "skipped" in msg:
                    print(f"{name}: {msg}", file=sys.stderr)
            sh(["make", "-s", "-C", md, "-f", f"V{name}.mk", "-j", str(jobs), *vr.MAKE_OPT, f"V{name}__ALL.a"])
        # many small partitions build side by side; a few large ones one after the other (memory)
        ncpu = max(1, min(len(os.sched_getaffinity(0)), int(os.environ.get("HDLPDES_CPUS", 1024))))
        nw = int(os.environ.get("HDLPDES_JOBS", ncpu if len(self.vfiles) > 8 else 1))
        with concurrent.futures.ThreadPoolExecutor(nw) as ex:
            objs = [f.result() for f in [ex.submit(one, mn, vf, max(1, ncpu // nw)) for mn, vf in self.vfiles.items()]]
        to = dict(zip(self.vfiles, (x for x, _, _ in objs)))
        self.cls = {p: to.get(mn, mn) for p, mn in self.parts.items()}
        write_if_changed(names, json.dumps(to))
        self.gated = self._gated()
        self.skipfall = {}
        if os.environ.get("HDLPDES_NO_SKIPFALL") is None:
            for p, mn in self.cls.items():
                if mn:
                    self.skipfall[p] = self._skip_fall(p, os.path.join(self.dir, f"obj_{mn}"))
        flags, vobjs = library(CFLAGS)
        # (every run begins with an analysis, which writes all its files again: mostly the same ones)
        cpp, new = write_if_changed(os.path.join(self.dir, "runtime.cpp"), f"// {' '.join(flags)}\n{self.runtime()}"), exe + ".new"
        if self.played:
            write_if_changed(os.path.join(self.dir, "links.json"), json.dumps(self.links))
        if fresh(exe, [cpp, *vobjs, *(a for _, _, a in objs)]):
            return exe
        cmd = ["g++", *flags, cpp, "-o", new]
        for _, md, _ in objs:
            cmd += ["-I", md]
        cmd += [vr.whole(a) for _, _, a in objs] + vobjs + ["-latomic"]
        sh(cmd)
        os.replace(new, exe)
        return exe


class Built(Split):
    """What the runs of a built split need of it, without its netlist. Analysing a chip takes one core for minutes and some gigabytes, and
    all the other cores that the run was given wait for it. So this is kept (see kept, main), until something changes that the split depends on."""
    KEEP = ("design", "mode", "dir", "k", "cls", "mods", "clocks", "chans", "nclasses", "unit_part", "laxreset", "gated", "comb_through", "built_in",
            "played", "play", "cells", "nets", "pname", "early")   # (the last four: signal_names)

    def __init__(self, sp):
        self.exe, self.text, self.waits = sp.build(), sp.describe(), sp.same_step()
        vars(self).update({x: v for x, v in vars(sp).items() if x in self.KEEP})
        self.time = os.stat(self.exe).st_mtime_ns

    def build(self):
        return self.exe

    def describe(self):
        return self.text

    def same_step(self):
        return self.waits


def kept(a):
    """(File that keeps the split of this command line once it is built, hash of all that the split depends on, the split from there or None)"""
    spec = os.path.abspath(a.partition.removeprefix("inst:"))
    if a.mode == "predict" or ":" in a.partition.removeprefix("inst:") or not spec.endswith(".json"):
        return None, None, None
    env = sorted(x for x in os.environ.items() if x[0].startswith("HDLPDES_") and x[0][8:] not in (
        "CPUS", "FNSTAT", "JOBS", "PLAY", "PROCS", "PROF", "RECORD", "STATE", "SUM", "VERBOSE", "WARM"))
    line = json.dumps([a.design, spec, a.tag, a.flow, a.no_replicate, a.expand_comb, a.dup_max, env])
    f = os.path.join(BUILD, a.design, f"built_{hashlib.sha1(line.encode()).hexdigest()[:12]}.pkl")
    here, sj = os.path.dirname(os.path.abspath(__file__)), json.load(open(spec))
    more = [os.path.join(os.path.dirname(spec), x) for x in [sj.get("rates"), "play" in sj and os.path.join(sj["play"]["from"], "crossing.json")] if x]
    tools = {os.path.abspath(m.__file__) for m in [*sys.modules.values()] if getattr(m, "__file__", None)}
    h = hashlib.sha1(json.dumps([line, vr.vinfo()[0], vr.definition(a.design)]).encode())
    for x in [spec, *more, *vr.sources(a.design), *sorted(x for x in tools if os.path.dirname(x) == here)]:
        h.update(open(x, "rb").read())
    try:
        key, sp = pickle.load(open(f, "rb"))
        # (HDLPDES_VERBOSE: to see what the analysis says)
        if key == h.hexdigest() and os.stat(sp.exe).st_mtime_ns == sp.time and fresh(f, sp.built_in) and not VERBOSE:
            return f, key, sp
    except (OSError, EOFError, AttributeError, ValueError, pickle.UnpicklingError):
        pass
    return f, h.hexdigest(), None


def run(exe, cycles, seed=1, po=None, threads=1, ratios=(), sums=False):
    r = subprocess.run([exe, str(cycles), str(seed), po or "-", str(threads)] + list(ratios), capture_output=True, text=True,
                       env=dict(os.environ, HDLPDES_SUM="1") if sums else None)
    if r.returncode:
        sys.exit(f"{exe} failed ({r.returncode}):\n{r.stderr[-2000:]}")
    if r.stderr.strip() and (po or not sums):    # (xcheck runs everything twice)
        print(r.stderr.strip()[-1000:], flush=True)
    return json.loads(r.stdout.strip().splitlines()[-1])


def timed(res, threads):
    """Says so if a run that was timed had more threads than CPUs."""
    if res.get("crowded"):
        print(f"warning: {threads} threads on {res['crowded']} CPU(s): they took turns, this says nothing about speed", file=sys.stderr)
    return res


def profile(sp, cycles, ratios, threads=1, env=None):
    """Per-partition eval() cost (TSC cycles per simulated cycle) from an instrumented run."""
    exe = sp.build()
    args = [exe, str(cycles), "1", "-", str(threads)] + list(vr.ratio_args(sp.design, ratios))
    out = subprocess.run(args, capture_output=True, text=True, check=True,
                         env=dict(os.environ, HDLPDES_PROF="1", **(env or {}))).stdout.strip().splitlines()
    pr = next(json.loads(l)["prof"] for l in out if l.startswith('{"prof"'))
    p2 = next(json.loads(l)["prof2"] for l in out if l.startswith('{"prof2"'))
    res = timed(json.loads(out[-1]), threads)
    tot = sum(r[0] + r[2] + r[4] + r[6] for r in pr)
    rows = []
    for p, r in enumerate(pr):
        c = r[0] + r[2] + r[4] + r[6]
        rows.append({"p": p, "tsc_per_cycle": c / cycles, "share": c / max(1, tot), "edge": r[0] / cycles,
                     "fall": r[6] / cycles, "comb": r[2] / cycles, "inputs": r[4] / cycles,
                     "evals_per_cycle": (r[1] + r[3] + r[5] + r[7]) / cycles,
                     "idle": p2[p]["idle"] / cycles if threads >= sp.k else None,
                     "state_bytes": p2[p]["state_bytes"], "save_tsc": p2[p]["save_tsc"],
                     "restore_tsc": p2[p]["restore_tsc"], "ng_runs": p2[p]["ng_runs"],
                     # per input channel: [channel, messages, messages that changed a value]
                     "inputs_activity": p2[p]["in"]})
    if getattr(sp, "unit_part", None):
        # feedback for tools/costs.py (provider fb): measured cost of each partition's units
        with open(os.path.join(BUILD, sp.design, "feedback.jsonl"), "a") as f:
            f.write(json.dumps({"split": os.path.basename(sp.dir), "threads": threads, "cycles": cycles,
                                "units": sp.unit_part, "tsc": [r["tsc_per_cycle"] for r in rows]}) + "\n")
    return rows, res


def xcheck(sp, cycles, seed, ratios, threads):
    if sp.played:                                # (the program itself compares everything with the recording)
        for th in threads:
            s1, s2 = (run(sp.build(), cycles, seed, po, th, vr.ratio_args(sp.design, ratios), True)["sums"] for po in ("+", None))
            other = [f"p{p}" for p, (x, y) in enumerate(zip(s1, s2)) if x != y]
            print(f"{sp.design} [{os.path.basename(sp.dir)}, {sp.k} part, {len(sp.played)} of them played]: {th} thread(s) vs the recording, {cycles} cycles: " +
                  (f"{', '.join(other)} publish{'es' if len(other) == 1 else ''} other values when the outputs are not recorded" if other else "MATCH"), flush=True)
            if other:
                return False
        return True
    exe, ref = sp.build(), vr.build(sp.design, 1)
    ra = vr.ratio_args(sp.design, ratios)
    ok = True
    with tempfile.TemporaryDirectory() as td:
        pv = os.path.join(td, "v.po")
        vr.run(ref, cycles, seed, pv, ra)
        a = open(pv).read().splitlines()
        for th in threads:
            ps = os.path.join(td, f"s{th}.po")
            s1 = run(exe, cycles, seed, ps, th, ra, True).get("sums", [])
            b = open(ps).read().splitlines()
            bad = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
            good = not bad and len(a) == len(b)
            # (a run that records the outputs settles everything before every rising edge, one that does not has to get by without)
            s2 = run(exe, cycles, seed, None, th, ra, True).get("sums", [])
            other = [f"p{p}" for p, (x, y) in enumerate(zip(s1, s2)) if x != y]
            ok &= good and not other
            print(f"{sp.design} [{os.path.basename(sp.dir)}, {sp.k} part]{' [' + ratios + ']' if ratios else ''}: "
                  f"{th} thread(s) vs monolithic verilator, {min(len(a), len(b))} cycles: "
                  + (f"{len(bad)} mismatching cycles, first {bad[:3]}" + ", without exact_resets" * sp.laxreset if not good else "MATCH" if not other else
                     f"equal, but {', '.join(other)} publish{'es' if len(other) == 1 else ''} other values when the outputs are not recorded"), flush=True)
    return ok


def bench(sp, threads, target, reps, ratios, mono=True):
    ra = vr.ratio_args(sp.design, ratios)
    exe = sp.build()
    m1 = vr.build(sp.design, 1)
    probe = vr.run(m1, 2000, ratios=ra)
    cycles = max(2000, int(target * 2000 / max(probe["wall_sec"], 1e-6)))
    rows = []

    def row(kind, th, res):
        timed(res[0], th)
        w = statistics.median(x["wall_sec"] for x in res)
        rows.append({"design": sp.design, "partition": os.path.basename(sp.dir), "k": sp.k, "kind": kind,
                     "flow": sp.mode, "classes": sp.nclasses,
                     "threads": th, "cycles": cycles, "wall": w, "cycles_per_sec": cycles / w,
                     "messages": res[0].get("messages"), "ratios": ratios})
    if mono:
        row("verilator", 1, vr.repeat(lambda: vr.run(m1, cycles, ratios=ra), reps))
        for th in threads:
            if th > 1:
                m = vr.build(sp.design, th)
                row("verilator", th, vr.repeat(lambda: vr.run(m, cycles, ratios=ra), reps))
    for th in threads:
        if th <= sp.k:
            row("gsplit", th, vr.repeat(lambda: run(exe, cycles, threads=th, ratios=ra), reps))
    base = rows[0]["cycles_per_sec"] if mono else None
    for r in rows:
        r["speedup_vs_verilator1"] = r["cycles_per_sec"] / base if mono else None
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["xcheck", "bench", "info", "profile", "predict"])
    ap.add_argument("design")
    ap.add_argument("partition")
    ap.add_argument("cycles", nargs="?", type=int, default=2000)
    ap.add_argument("seed", nargs="?", type=int, default=1)
    ap.add_argument("--threads", default=None)
    ap.add_argument("--target-sec", type=float, default=0.7)
    ap.add_argument("--reps", type=int, default=3, help="bench: at most so many runs each; no more once two agree within 1%% (default 3)")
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
    ap.add_argument("--state", action="store_true", help="xcheck: also compare all registers and memories at the end")
    ap.add_argument("--out")
    a = ap.parse_args()
    keep, key, sp = kept(a)
    sp = sp or Split(a.design, a.partition, a.tag, a.flow, not a.no_replicate, a.expand_comb, a.dup_max / 100)
    print(sp.describe(), flush=True)
    if sp.comb_through:
        sys.exit(2)
    if keep and a.mode != "info" and not isinstance(sp, Built):
        sp = Built(sp)                           # (the netlist is not needed any more: the simulators can have its memory)
        pickle.dump((key, sp), open(keep, "wb"), protocol=5)
    th = [int(x) for x in a.threads.split(",")] if a.threads else sorted({1, sp.k})
    if a.mode == "info":
        return
    if a.mode == "predict":
        vt = [vthreads(p) for p in range(sp.k)]
        R = th[-1] if a.threads else sp.k
        w, busy = sp.predict(vt, R, float(os.environ.get("HDLPDES_MONO_TSC", "1.36e6")))
        print(f"predicted: {w / 1e3:,.0f}k TSC per cycle; busy " + ", ".join(f"p{p} {b / 1e3:,.0f}k" for p, b in enumerate(busy)))
        return
    if a.mode == "xcheck":
        ok = xcheck(sp, a.cycles, a.seed, a.clock_ratio, th)
        if a.state:
            import statecheck                    # (it needs this module)
            ok &= not statecheck.compare(sp, a.cycles, a.seed, a.clock_ratio, min(max(th), sp.k))
        sys.exit(0 if ok else 1)
    if a.mode == "profile":
        pth = min(th[-1], sp.k)
        if NBAGATE and sp.build() and sp.gated:
            # change gating: profile both paths, keep the cheaper one per partition (nbagate.txt,
            # used by HDLPDES_NBAGATE=auto)
            on, _ = profile(sp, a.cycles, a.clock_ratio, pth, {"HDLPDES_NBAGATE": "1"})
            off, _ = profile(sp, a.cycles, a.clock_ratio, pth, {"HDLPDES_NBAGATE": "0"})
            pick = [int(sp.cls[x["p"]] in sp.gated and x["tsc_per_cycle"] < y["tsc_per_cycle"]) for x, y in zip(on, off)]
            for x, y, c in zip(on, off, pick):
                if sp.cls[x["p"]] not in sp.gated:
                    print(f"  p{x['p']}: {y['tsc_per_cycle']:>10,.0f} TSC/cycle, not gated (multithreaded, not recognised, or as the spec says)")
                    continue
                print(f"  p{x['p']}: gated {x['tsc_per_cycle']:>10,.0f} TSC/cycle, ungated {y['tsc_per_cycle']:>10,.0f}: "
                      f"{'gated' if c else 'ungated'} ({x['ng_runs'] / a.cycles:,.1f} function runs/cycle)")
            choice = ",".join(map(str, pick))
            open(os.path.join(sp.dir, "nbagate.txt"), "w").write(choice + "\n")
            print(f"HDLPDES_NBAGATE={choice} (saved for HDLPDES_NBAGATE=auto in {os.path.join(sp.dir, 'nbagate.txt')})")
        rows, res = profile(sp, a.cycles, a.clock_ratio, pth,     # (gated builds: with the choice just made)
                            {"HDLPDES_NBAGATE": "auto"} if NBAGATE and sp.gated else None)
        print(f"{pth} thread(s), {res['cycles']} cycles, {res['cycles'] / res['wall_sec']:,.0f} cycles/s (instrumented)")
        same = sp.same_step()
        for r in rows:
            print(f"  p{r['p']}: {r['tsc_per_cycle']:>10,.0f} TSC/cycle ({100 * r['share']:4.1f}%): edge {r['edge']:,.0f}, "
                  f"fall {r['fall']:,.0f}, comb phase {r['comb']:,.0f}, inputs {r['inputs']:,.0f}; {r['evals_per_cycle']:.2f} evals/cycle"
                  + (f"; idle {r['idle']:,.0f}" if r["idle"] is not None else ""))
            act = [(ci, m, c) for ci, m, c in r["inputs_activity"] if m]
            chg = sum(c for _, _, c in act) / max(1, sum(m for _, m, _ in act))
            print(f"      state {r['state_bytes'] / 1024:,.0f} KiB, checkpoint save {r['save_tsc']:,.0f} / restore "
                  f"{r['restore_tsc']:,.0f} TSC; inputs: {len(act)} channels, {100 * chg:.1f}% of messages change a value"
                  + "".join(f"\n        ch{ci} p{sp.chans[ci]['src']} l{sp.chans[ci]['phase'][0]} "
                            f"d{sp.chans[ci]['depth']} {sp.chans[ci]['bits']}b: "
                            f"{100 * c / m:.1f}%{' same-step' if ci in same else ''}" for ci, m, c in act))
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps({"design": sp.design, "partition": os.path.basename(sp.dir), "kind": "profile",
                                    "rows": rows}) + "\n")
        return
    for r in bench(sp, th, a.target_sec, a.reps, a.clock_ratio, not a.no_mono):
        print(f"{r['design']} [{r['partition']}] {r['kind']:9s} threads={r['threads']}: "
              f"{r['cycles_per_sec']:>12,.0f} cycles/s"
              + (f" ({r['speedup_vs_verilator1']:.2f}x)" if r["speedup_vs_verilator1"] else "")
              + (f"  msgs/cycle {r['messages'] / r['cycles']:.2f}" if r["kind"] == "gsplit" else ""))
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
