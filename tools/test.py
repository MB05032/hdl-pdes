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

--random runs tools/fuzz.py: random designs, cut at random, with all settings of the gate.

--auto partitions small designs automatically (tools/autosplit.py run: trace, search, build,
measure) and compares the results with monolithic Verilator."""
import itertools
import json
import os
import re
import subprocess
import sys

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
]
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
# depends on it and on what it clocks (715)
RANDOM = ["5 11 13 19 20 31 34 36 40 41:51", "43 48 50 53 58 --with mux", "28 37 39 --with open", "10 21 36 --with div,free",
          "329 350 502 510 524 --with div,free,open", "715 --with mux,icg,open,free,rst"]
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


def main():
    quick = "--quick" in sys.argv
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
    if "--split" in sys.argv:
        for d, n, th, r in SPLIT:
            out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "split_run.py"), "xcheck", d,
                                  str(n), "--threads", th] + (["--clock-ratio", r] if r else []),
                                 capture_output=True, text=True)
            for line in (out.stdout.strip().splitlines() or [f"{d}: error {out.stderr[-300:]}"]):
                ok = out.returncode == 0 and "MATCH" in line
                fails += not ok
                print(f"{'PASS' if ok else 'FAIL'}  split  {line}", flush=True)
    if "--split" in sys.argv:
        for (d, part, n, th, r, *more), g in itertools.product(GSPLIT, ("1", "5") if "--gated" in sys.argv else ("",)):
            env = dict(os.environ, **(more[0] if more else {}), **({"HDLPDES_NBAGATE": g} if g else {}), **({"HDLPDES_GATECHECK": "1"} if g == "5" else {}))
            out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "gsplit.py"), "xcheck", d, part,
                                  str(n), "--threads", th, "--state"] + (["--clock-ratio", r] if r else []),
                                 capture_output=True, text=True, env=env)
            lines = [l for l in out.stdout.splitlines() if "monolithic" in l or "registers and memories compared" in l]
            for line in lines or [f"{d} {part}: {(out.stdout + out.stderr).strip().splitlines()[-1:]}"]:
                ok = out.returncode == 0 and ("MATCH" in line or "all equal" in line)
                fails += not ok
                print(f"{'PASS' if ok else 'FAIL'}  gsplit {line}{' (gate mode 5)' if g == '5' else ''}", flush=True)
        # without HDLPDES_EXACT_RESETS, a reset in mid-run comes one clock edge late: the run has to say so
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "gsplit.py"), "xcheck", "softrst",
                              "inst:designs/specs/softrst_3.json", "3000", "--threads", "1"], capture_output=True, text=True)
        ok = "another partition asserted a reset" in out.stdout
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  gsplit softrst: a reset in mid-run is {'' if ok else 'NOT '}reported", flush=True)
        # what follows a reset that ends at a falling edge changes at rising edges only
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "gsplit.py"), "xcheck", "negclk",
                              "inst:designs/specs/negclk_3.json", "100", "--threads", "1"], capture_output=True, text=True)
        got = re.findall(r"p2 -> p1: .*changes on (.*)", out.stdout)
        ok = len(got) == 1 and "↓" not in got[0]
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  gsplit negclk: {'no' if ok else 'UNNEEDED'} messages at falling edges", flush=True)
    for args in RANDOM if "--random" in sys.argv else ():
        out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "fuzz.py"), *args.split()], capture_output=True, text=True)
        lines = out.stdout.strip().splitlines()
        bad = [x for x in lines if x.startswith("FAIL")] or ([f"no result: {out.stderr[-300:]}"] if out.returncode or not lines else [])
        for line in bad + [x for x in lines if x.startswith("refused")]:
            print(f"{'FAIL' if line in bad else '    '}  random {line}", flush=True)
        fails += len(bad)
        print(f"{'FAIL' if bad else 'PASS'}  {sum(x.startswith('EQUAL') for x in lines)} random designs equal ({args})", flush=True)
    if "--auto" in sys.argv:
        for d, w, r, k in AUTO:
            out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "autosplit.py"), "run", d, "--window", w, "--parts", k, "--tag", "_test",
                                  "--rounds", "2", "--effort", "10", "--top", "1", "--reps", "1"] + (["--clock-ratio", r] if r else []),
                                 capture_output=True, text=True)
            lines = [l for l in out.stdout.splitlines() if "monolithic" in l or "registers and memories compared" in l]
            for line in lines or [f"{d}: {(out.stdout + out.stderr).strip().splitlines()[-1:]}"]:
                ok = out.returncode == 0 and ("MATCH" in line or "all equal" in line)
                fails += not ok
                print(f"{'PASS' if ok else 'FAIL'}  auto   {line}", flush=True)
    print(f"\n{fails} failure(s)")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
