#!/usr/bin/env python3
"""Correctness sweep: every Time Warp configuration must reproduce the sequential
kernel's commit signature exactly (same set of committed transitions), on gate-level
and RTL netlists. For RTL netlists it also checks that event-driven (delta-cycle) and
levelized scheduling agree on every register transition.

--split adds the compiled partitioned runtime (tools/split_run.py): its primary
outputs must match monolithic Verilator cycle by cycle (needs verilator), and the registers
of the generic splits at the end as well. With --gated the generic splits are built and run
change-gated (tools/nbagate.py): as they normally run (HDLPDES_NBAGATE=1), and with a gate
that changes its mode every few evals (5) and is checked after every eval (HDLPDES_GATECHECK).

--random runs tools/fuzz.py: random designs, cut at random, with all settings of the gate, some of them as several dies that are
cut one by one. And it groups random statements.

--auto partitions small designs automatically (tools/autosplit.py run: trace, search, build,
measure) and compares the results with monolithic Verilator. Two of them die by die: the programs of the dies also run with TCP
between them, and with recordings that are damaged, and one design is never in one program until the end.

The cases of --split and --random run side by side, one per CPU (--jobs N: N of them), so any number of CPUs will do. The sweep
is a test of src/ and the netlists. It takes all CPUs for itself, and is left out if it has passed with the same binary, netlists
and configurations before (--sweep runs it anyway). --only RE: the cases whose name matches, without the sweep."""
import collections
import concurrent.futures
import contextlib
import hashlib
import inspect
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")
NL = os.path.join(ROOT, "designs", "netlists")

DESIGNS = ["s9234", "s38417", "fir16", "mac4", "crc_bank", "picorv32", "picorv32_rand"]
RTL_DESIGNS = ["mac4_rtl", "crc_bank_rtl", "systolic8_rtl", "picorv32_rand_rtl", "picorv32_mc4_rtl",
               "mdsoc_2x2_rtl"]
# multi-clock designs run with uneven clock ratios
DESIGN_ARGS = {"mdsoc_2x2_rtl": ["--clock-ratio", "clk=2,clk_d1=3,clk_link=1"]}
CONFIGS = [
    # (threads, lps, partition, cancel, delay, window_cycles[, extra args])
    (1, 1, "multilevel", "aggressive", "typed", 4),
    (2, 2, "multilevel", "aggressive", "typed", 4),
    (4, 4, "multilevel", "lazy", "typed", 4),
    (4, 4, "random", "aggressive", "typed", 0),
    (4, 8, "roundrobin", "lazy", "unit", 2),
    (2, 8, "cone", "aggressive", "random", 8),
    (3, 5, "dfs", "lazy", "typed", 1),
    (4, 4, "random", "lazy", "random", 0),
    (4, 4, "multilevel", "aggressive", "typed", 2, ["--gvt-mode", "sync"]),
    (4, 8, "random", "lazy", "typed", 0, ["--gvt-mode", "sync", "--gvt-us", "50"]),
    (4, 4, "random", "aggressive", "unit", 1, ["--gvt-us", "10"]),
    (4, 6, "cone", "lazy", "typed", 2, ["--gvt-us", "10"]),
    (4, 4, "multilevel", "lazy", "typed", 4, ["--lp-window", "auto"]),
    (4, 8, "cone", "aggressive", "typed", 0, ["--absorb", "off"]),
    (4, 4, "multilevel", "lazy", "typed", 16, ["--flop-edge", "0.1", "--lp-window", "0.5"]),
]
SPLIT = [  # (design, cycles, threads, clock ratios)
    ("mdsoc_2x2", 2000, "0,2", "clk=2,clk_d1=3,clk_link=1"),
    ("mdsoc_2x2_mb0", 2000, "2", ""),
    ("mdsoc_4x2_mb0", 1500, "0,4", "clk=2,clk_d1=3,clk_d2=5,clk_d3=4,clk_link=1"),
    ("mdsoc_4x2_l16", 1500, "4", "clk=4,clk_d1=5,clk_d2=6,clk_d3=7,clk_link=1"),
]
GSPLIT = [  # generic split (tools/gsplit.py): (design, partition, cycles, threads, clock ratios)
    ("mdsoc_4x2", "hier:4", 800, "1,4", "clk=2,clk_d1=3,clk_d2=5,clk_d3=4,clk_link=1"),
    ("mdsoc_2x2", "partan:hier:4", 800, "1,4", "clk=2,clk_d1=3,clk_link=1"),   # cuts inside dies
    ("mdsoc_4x2", "partan:domain:4", 800, "4", "clk=2,clk_d1=3,clk_d2=5,clk_d3=4,clk_link=1"),
    ("picorv32_mc4", "partan:metis:4", 800, "4", ""),
    ("mdsoc_4u", "hier:4", 800, "1,4", ""),             # units with non-default parameters
    ("mdsoc_4x2_l16", "hier:4", 800, "4", ""),
    ("systolic16", r"partan:band:row\[(\d+)\]:4", 800, "4", ""),              # netlist flow
    # clocks made inside the design (dividers, gates, DFS, a clock mux) crossing partitions
    ("clksoc", "inst:designs/specs/clksoc_dom4.json", 3000, "1,4", "clk=1,clk_aon=7"),
    ("clksoc", "inst:designs/specs/clksoc_mix3.json", 3000, "4", "clk=3,clk_aon=2"),
    ("clksoc", "inst:designs/specs/clksoc_gen5.json", 3000, "4", "clk=2,clk_aon=3"),
    ("clksoc", "inst:designs/specs/clksoc_units.json", 3000, "1,4", "clk=1,clk_aon=7"),    # every unit a partition: the gate of a divided clock too
    ("clksoc_c8", "inst:designs/specs/clksoc_c8_cores.json", 1500, "4", "clk=1,clk_aon=7"),   # a bus from four partitions, sampled on a derived clock
    ("clkgate", "inst:designs/specs/clkgate_3.json", 5000, "1,3", ""),        # users of a flattened clock gate in several partitions
    ("regbank", "inst:designs/specs/regbank_2.json", 5000, "1,2", ""),        # decoders and memories, mostly idle (for the gate)
    ("loops", "inst:designs/specs/loops_3.json", 5000, "1,3", ""),            # logic that Verilator settles in a loop (for the gate)
    ("twodrv", "inst:designs/specs/twodrv_2.json", 5000, "1,2", ""),          # nets with a constant as a second driver
    ("corner", "inst:designs/specs/corner_3.json", 5000, "1,3", ""),          # start values, a memory with contents, a three-state bus
    ("clkmux", "inst:designs/specs/clkmux_4.json", 5000, "1,4", ""),          # a switched clock, values sampled between two of their changes
    ("latein", "inst:designs/specs/latein_4.json", 3000, "1,4", "clk=1,clkb=2"),   # data inputs that change at the moment of a derived clock's edge
    ("softrst", "inst:designs/specs/softrst_3.json", 3000, "1,3", "", {"HDLPDES_EXACT_RESETS": "1"}),   # resets in mid-run
    ("negclk", "inst:designs/specs/negclk_3.json", 5000, "1,3", ""),          # an inverted clock, a reset that ends at a falling edge
    ("idle", "inst:designs/specs/idle_4.json", 3000, "1,4", "clk=1,cks=200", {"HDLPDES_RING": "2"}),    # partitions that hardly ever look at their inputs
    ("latches", "inst:designs/specs/latches_2.json", 5000, "1,2", ""),        # latches that are open when their data changes
    ("queues", "inst:designs/specs/queues_2.json", 5000, "1,2", ""),          # a bus goes through a queue, and behind it only a part of it is read
    ("pinrst", "inst:designs/specs/pinrst_2.json", 5000, "1,2", ""),          # data inputs reset registers, half a cycle before others sample them
]
WHOLE = [("mdsoc_4x2", "hier:4"), ("mdsoc_2x2", "partan:hier:4"), ("picorv32_mc4", "inst:designs/specs/picorv32_mc4_cores.json"),      # see whole()
         ("clksoc", "inst:designs/specs/clksoc_gen5.json"), ("clksoc_c8", "inst:designs/specs/clksoc_c8_cores.json"),
         ("queues", "inst:designs/specs/queues_2.json")]
AUTO = [  # automatic partitioning (tools/autosplit.py): (design, window, clock ratios, partitions)
    ("mdsoc_2x2", "2000:12000", "", "3"),
    ("clksoc", "2000:12000", "clk=1,clk_aon=7", "4"),
    ("systolic8", "2000:12000", "", "2"),               # no instances: units are clusters of flip-flops
    ("picorv32_rand", "2000:12000", "", "3"),           # one instance that is mostly its own logic
    ("regbank", "2000:12000", "", "2"),
    ("clkgate", "2000:12000", "", "3"),
    ("loops", "2000:12000", "", "3"),
    ("corner", "1000:11000", "", "2"),           # (merges the two drivers of its three-state bus)
    ("clkmux", "2000:12000", "", "3"),
    ("latein", "2000:12000", "clk=1,clkb=2", "2"),
    ("softrst", "500:6500", "", "2"),            # (finds out by itself that resets have to be followed exactly)
    ("negclk", "500:6500", "", "2"),
    ("latches", "500:6500", "", "2"),            # (merges a register with the latch it closes in the moment its data changes)
    ("manyclk", "500:6500", ",".join(f"clk{i}={1 + i % 4}" for i in range(32)), "2"),     # (32 clocks, as many as there can be)
]
# random designs (tools/fuzz.py). Most of these have found something: clocks without a level of their own (5, 11, 13, 36, 40), a unit that
# clocks itself with its own divider (19, 34), statements lost in regrouping (20), a latch that opens at the edge that takes its value (31);
# with a clock multiplexer in each: the reset at time 0 (43), a looped-back clock that closes a latch in the moment its data changes (48), outputs
# that are constants (50, 58), falling edges skipped although a trigger expression follows them (53); with units of latches: data inputs that
# change late already at the start (28), latches whose data arrives before the enable that closes them (37, 39); with dividers that no
# reset stops: a reset that ends before the last clock edges of its moment (10, 21, 36); with dividers and latches: logic that waits for a
# value but not for the earlier version of it that brought the change (350), a unit that nothing reads (329), a latch that the reset closes
# at time 0 (502), a latch on a derived clock whose data comes from registers on the same clock (510), and with exact resets the end of
# the reset, which postponed the clocks of the dividers that it resets (524), a derived clock whose level cannot be found because an output
# depends on it and on what it clocks (715); a latch whose enable comes from another partition later in the time step than its data changes
# (1097), one that a clock opens and a data input closes in the same moment (1223), the automatic flow when its first choice cannot run (934)
# or when a unit settles before one of its phases (1097);
# data inputs that make clock edges (3003, 3008), or reset a divider (3009); a partition that reads a clock as data and has nothing else to do at
# its falling edge (6111). Cut die by die: a clock maker copied into a die that did not have it in the recording (207), outputs that another die
# put out in the recording (217), a recording without exact resets for a die that needs them (219); data inputs that reset registers half a cycle
# before others sample them (404); a divider that a register on another clock resets (535), and a memory on such a clock that reads a register of
# another partition which is reset in the same time step, after its new value (716); a clock that is left to Verilator's loop while the clock of
# the registers that make it is not (8059)
RANDOM = ["5 11 13 19 20 31 34 36 40 41:51 1097", "43 48 50 53 58 --with mux", "28 37 39 --with open", "10 21 36 --with div,free",
          "329 350 502 510 524 --with div,free,open", "715 --with mux,icg,open,free,rst", "1223 --with div,free,open,mux,icg", "934 1097 --auto",
          "3003 3008 3009 --with pin,mux", "6111 --with srst,ckd,rst,div", "1:12 --dies", "207 217 219 --dies --with init,nest",
          "301:306 --whole --with nest,icg,mux,div", "404 --with nest,twin,rst,init,pin,mux",
          "535 --with neg,rst,pin,mem,nest", "716 --with rst,clk2,div,sync", "8059 --with rst,clk2,div,sync,nest"]
RTL_EXTRA = [  # delta-cycle (event-driven) scheduling of RTL netlists
    (4, 4, "multilevel", "lazy", "unit", 4, ["--sched", "event"]),
    (4, 8, "random", "aggressive", "typed", 0, ["--sched", "event"]),
    (3, 6, "cone", "lazy", "unit", 2, ["--sched", "event", "--gvt-mode", "sync"]),
]


def seq(design, extra):
    cmd = [BIN, "sim", os.path.join(NL, design + ".net"), "--cycles", "300", "--json", "-"] + extra + \
        DESIGN_ARGS.get(design, [])
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    return json.loads(out.stdout.strip().splitlines()[-1])["seq"]


def sweep(quick):
    """The Time Warp configurations; returns the number of failures."""
    designs = DESIGNS[:2] if quick else DESIGNS
    rtl = RTL_DESIGNS[2:4] + RTL_DESIGNS[-1:] if quick else RTL_DESIGNS
    fails = 0
    for d in rtl:
        ev, lv = seq(d, ["--sched", "event"]), seq(d, ["--sched", "levelized"])
        ok = ev["reg_signature"] == lv["signature"] and ev["reg_transitions"] == lv["transitions"]
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {d:17s} seq: event-driven vs levelized register transitions "
              f"({lv['transitions']} transitions)", flush=True)
    runs = list(itertools.product(designs, CONFIGS)) + list(itertools.product(rtl, CONFIGS + RTL_EXTRA))
    for d, cfg in runs:
        t, l, p, c, dl, w = cfg[:6]
        extra = cfg[6] if len(cfg) > 6 else []
        cmd = [BIN, "sim", os.path.join(NL, d + ".net"), "--kernel", "tw", "--threads", str(t),
               "--lps", str(l), "--partition", p, "--cancel", c, "--delay", dl,
               "--window-cycles", str(w), "--cycles", "300" if d.endswith("_rtl") else "120",
               "--verify", "--json", "-"] + extra + DESIGN_ARGS.get(d, [])
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            js = json.loads(out.stdout.strip().splitlines()[-1])
            ok = js.get("verified", False)
            tw = js["tw"]
            info = (f"eff {100 * tw['efficiency']:5.1f}%  rollbacks {tw['rollbacks']:6d}  "
                    f"anti {tw['anti_sent']:6d}  lazy_hits {tw['lazy_hits']:5d}")
        except Exception as e:  # noqa: BLE001
            ok, info = False, f"error: {e} {out.stderr[-300:] if 'out' in dir() else ''}"
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {d:17s} t={t} lps={l} {p:10s} {c:10s} {dl:6s} w={w} "
              f"{' '.join(extra):34s} {info}",
              flush=True)
    return fails


def sweep_key(quick):
    """What the sweep depends on: the simulator, the netlists, and its lists and functions here."""
    h = hashlib.sha1(json.dumps([quick, DESIGNS, RTL_DESIGNS, DESIGN_ARGS, CONFIGS, RTL_EXTRA, inspect.getsource(sweep), inspect.getsource(seq)]).encode())
    for f in [BIN] + [os.path.join(NL, d + ".net") for d in DESIGNS + RTL_DESIGNS]:
        h.update(open(f, "rb").read())
    return h.hexdigest()


def tool(script, *args, env=None):
    return subprocess.run([sys.executable, os.path.join(ROOT, "tools", script), *args], capture_output=True, text=True, env=dict(os.environ, **(env or {})))


def compared(kind, name, out, note=""):
    """(ok, line) for each comparison with monolithic Verilator that a run reports."""
    lines = [l for l in out.stdout.splitlines() if "monolithic" in l or "registers and memories compared" in l]
    return [(out.returncode == 0 and ("MATCH" in l or "all equal" in l), f"{kind} {l}{note}")
            for l in lines or [f"{name}: {(out.stdout + out.stderr).strip().splitlines()[-1:]}"]]


def split_run(d, n, th, r):
    out = tool("split_run.py", "xcheck", d, str(n), "--threads", th, *(["--clock-ratio", r] if r else []))
    return [(out.returncode == 0 and "MATCH" in l, f"split  {l}") for l in out.stdout.strip().splitlines() or [f"{d}: error {out.stderr[-300:]}"]]


def gsplit(d, part, n, th, r, env, g):
    env = {**env, **({"HDLPDES_NBAGATE": g} if g else {}), **({"HDLPDES_GATECHECK": "1"} if g == "5" else {})}
    return compared("gsplit", f"{d} {part}", tool("gsplit.py", "xcheck", d, part, str(n), "--threads", th, "--state", *(["--clock-ratio", r] if r else []), env=env),
                    " (gate mode 5)" if g == "5" else "")


def reported():
    """Without HDLPDES_EXACT_RESETS, a reset in mid-run comes one clock edge late: the run has to say so."""
    ok = "another partition asserted a reset" in tool("gsplit.py", "xcheck", "softrst", "inst:designs/specs/softrst_3.json", "3000", "--threads", "1").stdout
    return [(ok, f"gsplit softrst: a reset in mid-run is {'' if ok else 'NOT '}reported")]


def unneeded():
    """What follows a reset that ends at a falling edge changes at rising edges only."""
    got = re.findall(r"p2 -> p1: .*changes on (.*)", tool("gsplit.py", "xcheck", "negclk", "inst:designs/specs/negclk_3.json", "100", "--threads", "1").stdout)
    ok = len(got) == 1 and "↓" not in got[0]
    return [(ok, f"gsplit negclk: {'no' if ok else 'UNNEEDED'} messages at falling edges")]


def between():
    """Registers that no unit holds go where they leave the fewest bits to send. Each of those between the cores of picorv32_mc4 is
    written by one core and read by the next, so the partitions form a ring."""
    out = tool("gsplit.py", "xcheck", "picorv32_mc4", "inst:designs/specs/picorv32_mc4_cores.json", "800", "--threads", "4")
    got = sorted(set(re.findall(r"p(\d) -> p(\d):", out.stdout)))
    ok = got == [("0", "1"), ("1", "2"), ("2", "3"), ("3", "0")]
    return compared("gsplit", "picorv32_mc4", out) + [(ok, f"gsplit picorv32_mc4: the registers between the cores are{'' if ok else ' NOT'} with the core that writes them")]


def whole(d, part):
    """A large module that the design has in several places stays a module in the analysis (Split._repeated in tools/gsplit.py). The split has to be
    the same with every module whole as with all of them flattened into their units."""
    code = ('import sys; sys.path.insert(0, "tools"); import gsplit; sp = gsplit.Split(*sys.argv[1:]); print(len(sp.post["modules"]), file=sys.stderr); '
            'print(sp.describe(), sp.runtime(), *(open(f).read() for _, f in sorted(sp.vfiles.items())))')
    a, b = (subprocess.run([sys.executable, "-c", code, d, part], cwd=ROOT, capture_output=True, text=True, env=dict(os.environ, HDLPDES_KEEP=x)) for x in ("0", str(1 << 60)))
    n, k = ((x.stderr.split() or ["?"])[-1] for x in (a, b))
    ok = a.returncode == b.returncode == 0 and a.stdout == b.stdout and int(n) > int(k)
    return [(ok, f"gsplit {d} [{part}]: {'the same' if ok else 'NOT the same'} split from an analysis with {n} modules and with {k}")]


def memories():
    """Another program in a memory. If the memory is in a module that the split takes apart (the top one, or one with a unit in it), its
    contents are built in, and the split has to be made again. In a module of its own it reads the file when a run starts."""
    out = []
    ports = "input clk, input rst_n, input [7:0] p, output reg [15:0] w"
    with tempfile.TemporaryDirectory() as td:
        for name, own in (("rom_top", False), ("rom_mid", False), ("rom_own", True)):
            hexf, v, spec = (os.path.join(td, name + x) for x in (".hex", ".v", "_2.json"))
            rom = "  reg [15:0] rom [0:255];\n  initial $readmemh(%s, rom);\n  always @(posedge clk) w <= rom[p]%s;\n"
            top, unit = {"rom_top": ("  reg [15:0] w;\n" + rom % (f'"{hexf}"', ""), "u0"),
                         "rom_mid": (f'  wire [15:0] w;\n  mid #(.FILE("{hexf}")) m(clk, rst_n, p, w);\n', "m.x"),
                         "rom_own": ("  wire [15:0] w;\n  leaf m(clk, rst_n, p, w);\n", "u0")}[name]
            with open(v, "w") as h:
                h.write(f"module {name}(input clk, input rst_n, input [7:0] x, output [15:0] a, output [15:0] b);\n  reg [7:0] p;\n{top}"
                        "  always @(posedge clk or negedge rst_n) if (!rst_n) p <= 0; else p <= p + 1 + x[0];\n"
                        "  acc u0(clk, rst_n, w, a);\n  acc u1(clk, rst_n, a ^ w, b);\nendmodule\n"
                        "module acc(input clk, input rst_n, input [15:0] d, output reg [15:0] q);\n"
                        "  always @(posedge clk or negedge rst_n) if (!rst_n) q <= 0; else q <= {q[14:0], q[15]} + d;\nendmodule\n"
                        f"module leaf({ports});\n" + rom % (f'"{hexf}"', "") + "endmodule\n"
                        f'module mid #(parameter FILE = "") ({ports});\n  wire [15:0] y;\n  acc x(clk, rst_n, w, y);\n' + rom.replace("initial", 'initial if (FILE != "")') % ("FILE", " ^ y") + "endmodule\n")
            json.dump({"sources": [v], "clocks": ["clk"], "reset": ["rst_n", 0]}, open(os.path.join(td, name + ".json"), "w"))
            json.dump({"units": {unit: 0, "u1": 1}}, open(spec, "w"))
            made = []
            for program in 1, 2:
                time.sleep(1.1)                  # (files are compared by time)
                r = random.Random(program)
                with open(hexf, "w") as h:
                    h.write("".join(f"{r.randrange(65536):04x}\n" for _ in range(256)))
                got = tool("gsplit.py", "xcheck", name, "inst:" + spec, "2000", "--threads", "2", env={"HDLPDES_DEFS": td})
                out += compared("gsplit", name, got, f" (program {program})")
                there = re.search(r"\[(\w+), 2 part\]", got.stdout)
                made.append(there and os.path.getmtime(os.path.join(ROOT, "build", "gsplit", name, there[1], "Vsplit")))
            out.append((all(made) and (made[0] == made[1]) == own, f"gsplit {name}: split {'kept' if made[0] == made[1] else 'made again'} for another program"))
    return out


def fuzz(seed, more):
    out = tool("fuzz.py", str(seed), "--jobs", "1", *more)
    line = next((x for x in out.stdout.splitlines() if x.startswith(("EQUAL", "refused", "FAIL"))), f"FAIL {seed}: no result: {out.stderr[-300:]}")
    return [(out.returncode == 0 and not line.startswith("FAIL"), f"random {line}")]


def pieces(cases=1500):
    """Regroup.nodes() on random statements: its pieces can be put in an order, and without a limit on their weight they are the ones
    that brute force finds: the statements that write the same variable, with all that lies between them."""
    from regroup import Item, Regroup
    rng, wrong, loops = random.Random(1), 0, 0
    g = types.SimpleNamespace(edges=Regroup.edges, stat=collections.Counter())
    g.link = lambda V: Regroup.link(g, V)
    for _ in range(cases):
        n = rng.choice((8, 15, 30))
        nv, its, up = rng.choice((n // 2, n, 2 * n)) + 3, [], list(range(n))
        for _ in range(n):
            it = Item()
            it.w, it.need, it.W, it.R = rng.choice((1, 5, 20)), 0, set(rng.sample(range(nv), rng.choice((1, 1, 2)))), set(rng.sample(range(nv), rng.choice((0, 1, 2, 3))))
            its.append(it)
        for x in range(nv):
            q = [up[i] for i, it in enumerate(its) if x in it.W]
            up = [q[0] if u in q else u for u in up]
        while True:
            after = [0] * n                      # bit b of after[a]: the piece b depends on the piece a
            for i, ps in enumerate(Regroup.edges(its)):
                for j in ps:
                    after[up[j]] |= 1 << up[i]
            for k, a in itertools.product(range(n), range(n)):
                if after[a] >> k & 1:
                    after[a] |= after[k]
            pair = next(((a, b) for a in range(n) for b in range(a) if after[a] >> b & after[b] >> a & 1), None)
            if not pair:
                break
            up = [pair[0] if u == pair[1] else u for u in up]
        for g.between in (1e9, 30, 5):
            V = Regroup.nodes(g, its, False)
            left, ready = [v.npred for v in V], [v for v in V if not v.npred]
            for v in ready:
                for j in v.succ:
                    left[j] -= 1
                    if not left[j]:
                        ready.append(V[j])
            loops += len(ready) < len(V)
            wrong += g.between == 1e9 and sorted(v.at for v in V) != sorted([i for i in range(n) if up[i] == u] for u in set(up))
    return [(not wrong and not loops, f"random statements, {cases} cases: {wrong} not grouped as by brute force, {loops} without an order")]


def auto(d, w, r, k):
    return compared("auto  ", d, tool("autosplit.py", "run", d, "--window", w, "--parts", k, "--tag", "_test", "--rounds", "2", "--effort", "10", "--top", "1",
                                      "--reps", "1", *(["--clock-ratio", r] if r else [])))


def dies(d, names, w, r, k):
    """Die by die: every kind of die is cut while the others are played from a recording, then the programs of all dies run connected, and all
    dies in one program."""
    opts = ["--window", w, "--parts", k, "--tag", "_test", "--reps", "1", *(["--clock-ratio", r] if r else [])]
    out = tool("autosplit.py", "run", d, "--dies", names, "--rounds", "1", "--effort", "10", "--top", "1", *opts)
    want = ("equal to monolithic Verilator", "vs the recording", "registers and memories compared", ": the same as in the recording")
    found = [next((ln for ln in out.stdout.splitlines() if x in ln), None) for x in want]
    res = [(out.returncode == 0 and ln is not None and ("vs the" not in ln or "MATCH" in ln) and ("compared" not in ln or "all equal" in ln),
            f"dies   {ln or d + ': nothing ' + x + ': ' + str((out.stdout + out.stderr).strip().splitlines()[-1:])}") for x, ln in zip(want, found)]
    return res + compared("dies  ", d, tool("autosplit.py", "join", d, *opts)) if out.returncode == 0 else res


def die_runs(d):
    """({name of a die: directory of its split}, the directory of the recordings) after dies()."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import autosplit
    x = json.load(open(os.path.join(autosplit.out_dir(d), "kinds.json")))
    return {n: os.path.join(ROOT, "build", "gsplit", d, f"{n}_best_test_inst{autosplit.vr.vtag()}_gated") for n in x["names"]}, os.path.join(x["dir"], "rec_w")


def damaged(d, cycles):
    """A bit that is wrong in a recording, of what a die gets or of what it sends, is noticed by the run that plays it; so are another seed
    and clocks with other ratios."""
    (name, split), rec = next(iter(die_runs(d)[0].items())), die_runs(d)[1]
    links, res = json.load(open(os.path.join(split, "links.json"))), []

    def code(play, seed="1", *ratios):
        return subprocess.run([os.path.join(split, "Vsplit"), str(cycles), seed, "+", "1", *ratios], capture_output=True, env=dict(os.environ, HDLPDES_PLAY=play)).returncode
    with tempfile.TemporaryDirectory() as td:
        for what, k in ("gets", "needs"), ("sends", "gives"):
            bad, (ci, runs) = shutil.copytree(rec, os.path.join(td, what)), next(iter(links[k].items()))
            bit = sum(runs[-1]) - 1              # (the last one of a link says that there is something: it matters)
            with open(os.path.join(bad, ci), "r+b") as f:
                f.seek(8 * (2 + bit // 64) * 20 + 8 + bit // 8)                  # (the 21st message, if they have as many words as that)
                x = f.read(1)
                f.seek(-1, 1)
                f.write(bytes([x[0] ^ 1 << bit % 8]))
            res.append((code(bad) == 5, f"dies   {d} {name}: a wrong bit in the recording of what it {what}"))
        res += [(code(rec) == 0, f"dies   {d} {name}: the recording as it was"), (code(rec, "2") == 2, f"dies   {d} {name}: a recording with another seed is refused"),
                (code(rec, "1", "3") == 2, f"dies   {d} {name}: a recording with other clocks is refused")]
    return res


@contextlib.contextmanager
def far():
    "Two hosts that are this computer, for tools/connect.py: with a shell instead of ssh. They have their own rings, and TCP between them."
    with tempfile.TemporaryDirectory() as td:
        sh = os.path.join(td, "rsh")
        with open(sh, "w") as f:
            f.write('#!/bin/sh\nshift\nexec sh -c "$*"\n')
        os.chmod(sh, 0o755)
        with mock.patch.dict(os.environ, HDLPDES_RSH=sh, HDLPDES_CPUS="0"):      # (neither of the two has the CPUs for itself)
            yield ["localhost", "127.0.0.1"]


def relayed(d, cycles):
    """The programs of two dies as on two computers. If one of them fails, everything ends."""
    splits, rec = die_runs(d)
    import connect
    res, left = [], lambda: [x for x in os.listdir("/dev/shm") if x.startswith("hdlpdes.") and not os.path.exists(f"/proc/{x.split('.')[1]}")]  # noqa: E731
    with far() as hosts:
        dies = [{"cmd": [os.path.join(x, "Vsplit"), str(cycles), "1", "+", "2"], "threads": 2, **{k: list(v) for k, v in json.load(open(os.path.join(x, "links.json"))).items()
                                                                                                if k in ("gives", "needs")}} for x in splits.values()]
        for what, env, want in (("the same as in the recording", {}, None), ("one of them stops, and so do all", {"HDLPDES_PLAY": "/dev/null"}, 2)):
            try:
                connect.run(dies, {"HDLPDES_PLAY": rec, "HDLPDES_SUM": "1", "HDLPDES_NBAGATE": "1", **env}, hosts)
                got = None
            except connect.Failed as e:
                got = e.code
            res.append((got == want and not left(), f"dies   {d}: two programs with TCP between them, {cycles} cycles: {what}" + f" (ended with {got})" * (got != want)))
    return res


def apart(d, names, w, k):
    """Die by die without a program that has all dies, each on a computer of its own, where it is cut. Then these programs record more cycles. Nothing of
    that is compared with monolithic Verilator: this is done here, with all dies in one program."""
    opts = ["--parts", k, "--tag", "_test", "--reps", "1", "--dies", names]
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import autosplit
    shutil.rmtree(autosplit.out_dir(d))          # (from the start: it finds out by itself that the dies reset each other)
    res, longer = [], f"{w}0"
    with far() as hosts:
        for cmd, want in ((["run", d, "--window", w, "--apart", "--rounds", "1", "--effort", "10", "--top", "1"],
                           ("resets are signals like any other", "programs and not compared with monolithic Verilator", "@localhost: ", "@127.0.0.1: ", "on 2 computers")),
                          (["dies", d, "--window", longer, "--recut"], (f"{longer.split(':')[1]} cycles recorded",)),
                          (["connect", d, "--window", longer], (f"{longer.split(':')[1]} cycles: the same as in the recording",))):
            out = tool("autosplit.py", *cmd, *opts, "--hosts", ",".join(hosts))
            res += [(out.returncode == 0 and ln is not None, f"dies   {d}: {ln or 'nothing ' + x + ': ' + str((out.stdout + out.stderr).strip().splitlines()[-1:])}")
                    for x in want for ln in [next((ln for ln in out.stdout.splitlines() if x in ln), None)]]
            if out.returncode:
                return res
    return res + compared("dies  ", d, tool("autosplit.py", "join", d, "--window", longer, *opts))


def cases():
    """[(name, what it shares its build directories with, function that returns [(ok, line)])]"""
    C = []
    if "--split" in sys.argv:
        C += [(f"split {d}", d, lambda c=c: split_run(*c)) for c in SPLIT for d in c[:1]]
        for (d, part, n, th, r, *more), g in itertools.product(GSPLIT, ("1", "5") if "--gated" in sys.argv else ("",)):
            C.append((f"gsplit {d} {part}" + f" gate {g}" * bool(g), d, lambda a=(d, part, n, th, r, more[0] if more else {}, g): gsplit(*a)))
        C += [("gsplit softrst reported", "softrst", reported), ("gsplit negclk unneeded", "negclk", unneeded),
              ("gsplit picorv32_mc4 between", "picorv32_mc4", between), ("gsplit memories", "rom", memories)]
        C += [(f"gsplit {d} {part} whole", d, lambda a=(d, part): whole(*a)) for d, part in WHOLE]
    if "--random" in sys.argv:
        C.append(("random statements", "", pieces))
    for args in RANDOM if "--random" in sys.argv else ():
        a = args.split()
        k = next((i for i, x in enumerate(a) if x.startswith("--")), len(a))
        for x in a[:k]:
            lo, _, hi = x.partition(":")
            C += [(f"random {n} {' '.join(a[k:])}".strip(), f"fz{n}", lambda n=n, m=a[k:]: fuzz(n, m)) for n in range(int(lo), int(hi or lo) + 1)]
    return C


def side_by_side(C, jobs):
    """Runs the cases, `jobs` at a time but never two of the same design (they build the same things), and prints what each of them
    found when it is done. Returns the number of failures."""
    groups, failed = {}, []
    for c in C:
        groups.setdefault(c[1], []).append(c)

    def group(cs):
        for name, _, run in cs:
            try:
                found = run()
            except Exception as e:  # noqa: BLE001
                found = [(False, f"{name}: {e!r}")]
            failed.extend(line for ok, line in found if not ok)
            print("".join(f"{'PASS' if ok else 'FAIL'}  {line}\n" for ok, line in found), end="", flush=True)
    if jobs > 1:                                 # (each builds with one CPU, and its waiting threads make way for others)
        os.environ["HDLPDES_CPUS"] = "1"
    with concurrent.futures.ThreadPoolExecutor(jobs) as ex:
        list(ex.map(group, sorted(groups.values(), key=len, reverse=True)))
    os.environ.pop("HDLPDES_CPUS", None)
    return len(failed)


def main():
    def option(name, default):
        return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default
    if not {x for x in sys.argv[1:] if x.startswith("-")} <= {"--split", "--gated", "--random", "--auto", "--only", "--jobs", "--quick", "--sweep"}:
        sys.exit(__doc__)
    quick, only, fails = "--quick" in sys.argv, option("--only", ""), 0
    if not only:
        stamp, key = os.path.join(ROOT, "build", "sweep.txt"), sweep_key(quick)
        if "--sweep" not in sys.argv and os.path.exists(stamp) and key in open(stamp).read().split():
            print("PASS  Time Warp sweep: same simulator, netlists and configurations as when it last passed (--sweep runs it)", flush=True)
        else:
            fails += sweep(quick)
            if not fails:
                print(key, file=open(stamp, "a"))
    fails += side_by_side([c for c in cases() if re.search(only, c[0])], int(option("--jobs", len(os.sched_getaffinity(0)))))
    for c in AUTO if "--auto" in sys.argv else ():       # (one after the other: they measure, and use all CPUs themselves)
        for ok, line in auto(*c) if re.search(only, f"auto {c[0]}") else ():
            fails += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {line}", flush=True)
    for run in (lambda: dies("mdsoc_2x2", "die0,die1", "2000:12000", "", "2"), lambda: damaged("mdsoc_2x2", 12000), lambda: relayed("mdsoc_2x2", 12000),
                lambda: apart("softrst", "a+mon,b+ctl", "500:6500", "2")) if "--auto" in sys.argv and re.search(only, "auto dies") else ():
        for ok, line in run():
            fails += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {line}", flush=True)
    print(f"\n{fails} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
