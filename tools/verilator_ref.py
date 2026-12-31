#!/usr/bin/env python3
"""Verilator reference for the RTL benchmarks: correctness cross-check and speed baseline.

Builds a Verilator model of a design's Verilog with a C++ testbench that applies the
exact hdlpdes stimulus (same per-bit hash, clock phases and reset), then either dumps
primary outputs before every rising edge (for comparison with `hdlpdes --po-dump`) or
times a long run. Verilator's own multithreading (--threads N) gives a parallel RTL
reference point.

usage:
  tools/verilator_ref.py xcheck <design> [cycles] [seed]
  tools/verilator_ref.py bench  <design> [--threads 1,4] [--target-sec S] [--reps N] [--out FILE]
<design> is a benchmark name with designs/netlists/<design>_rtl.net present.
"""
import argparse
import glob
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")
NL = os.path.join(ROOT, "designs", "netlists")
PICO = os.path.join(ROOT, "designs", "third_party", "picorv32", "picorv32.v")
RTL = os.path.join(ROOT, "designs", "rtl")
SOURCES = {
    "picorv32_rand": [f"{RTL}/picorv32_rand.v", PICO],
    "picorv32_mc4": [f"{RTL}/picorv32_mc4.v", f"{RTL}/picorv32_rand.v", PICO],
    "systolic8": [f"{RTL}/systolic8.v", f"{RTL}/systolic_array.v"],
    "systolic16": [f"{RTL}/systolic16.v", f"{RTL}/systolic_array.v"],
}
BUILD = os.path.join(ROOT, "build", "verilator")
# Which Verilator (HDLPDES_VERILATOR=path of a verilator executable; default the one on
# PATH). Builds with another Verilator go in directories of their own (suffix vtag()).
VERILATOR = os.environ.get("HDLPDES_VERILATOR", "verilator")
_VI = {}


def vinfo():
    """(version string, include directory) of the selected Verilator."""
    if not _VI:
        ver = subprocess.run([VERILATOR, "--version"], capture_output=True, text=True).stdout.split()
        root = subprocess.run([VERILATOR, "--getenv", "VERILATOR_ROOT"], capture_output=True,
                              text=True).stdout.strip()
        _VI["ver"] = ver[1] if len(ver) > 1 else "?"
        _VI["rev"] = ver[-1] if len(ver) > 3 else ""
        _VI["inc"] = os.path.join(root, "include") if root else "/usr/share/verilator/include"
    return _VI["ver"], _VI["inc"]


def vversion():
    """(major, minor) of the selected Verilator."""
    return tuple(int(x) for x in vinfo()[0].split(".")[:2])


def vtag():
    """Build directory suffix: "" for the default Verilator, else e.g. _v5055."""
    if "HDLPDES_VERILATOR" not in os.environ:
        return ""
    return "_v" + vinfo()[0].replace(".", "")
ROCKET = os.path.join(ROOT, "designs", "third_party", "rocket")
ROCKET_CFG = {"rocket_s4": "small_4_1", "rocket_s8": "small_8_1"}   # tools/gen_rocket.py
# Designs without an hdlpdes netlist (too large for the interpreter): ports come from the
# top module's Verilog header, clocks and reset from here.
META = {d: {"clocks": ["clock"], "reset": ("reset", 1)} for d in ROCKET_CFG}
# derived-clock SoC (rtl/clksoc.v): clocks made inside the design from clk and clk_aon
for _d in ("clksoc", "clksoc_c4", "clksoc_c8"):
    META[_d] = {"clocks": ["clk", "clk_aon"], "reset": ("rst_n", 0)}
# OpenTitan Earl Grey (tools/gen_ot.py): one input clock; clkmgr and AST derive the rest
OT = os.path.join(ROOT, "build", "ot")
META["ot_eg"] = {"clocks": ["clk_i"], "reset": ("rst_ni", 0)}
# Any other design: designs/defs/NAME.json, NAME being its top module:
#   {"sources": [files, relative to the repository; the first one holds the top module],
#    "clocks": [clock inputs], "reset": [reset input, active value], "defines": [...]}
# The other inputs of the top module get the benchmark's random stimulus.
DEFS = os.path.join(ROOT, "designs", "defs")               # (and $HDLPDES_DEFS)
CFLAGS = os.environ.get("HDLPDES_CFLAGS", "-O2 -march=native")
# Verilator puts code that runs once (constructors, start values, the first settling) into files of their own, *__Slow.cpp, and
# compiles them without optimization. An -O2 in its -CFLAGS would undo that: in Earl Grey's largest partition these files took
# 40% of the compile time. So the -O goes to the files that run all the time only. Where both kinds hold a copy of an inline
# function, the linker keeps the first one it sees: with --whole-archive that is the optimized one (see VK_OBJS in verilated.mk)
OPT = ([x for x in CFLAGS.split() if x.startswith("-O")] or ["-O2"])[-1]
MODEL_CFLAGS = [a for x in CFLAGS.split() if not x.startswith("-O") for a in ("-CFLAGS", x)]
MAKE_OPT = [f"OPT_FAST={OPT}", f"OPT_GLOBAL={OPT}", "OPT_SLOW=-O0"]
_DEF = {}
_READ = {}


def whole(lib):
    """Linker argument for one of Verilator's archives: all of its objects, in their order."""
    return f"-Wl,--whole-archive,{lib},--no-whole-archive"


def described(design):
    """The design's description file, or None."""
    return next((f for f in (os.path.join(x, design + ".json") for x in (os.environ.get("HDLPDES_DEFS"), DEFS) if x) if os.path.exists(f)), None)


def definition(design):
    """What the design's description file says, or None."""
    if design not in _DEF:
        f = described(design)
        _DEF[design] = d = json.load(open(f)) if f else None
        if d:
            META[design] = {"clocks": d["clocks"], "reset": tuple(d["reset"]) if d.get("reset") else None}
    return _DEF[design]


def defines(design):
    """Preprocessor defines (Verilator and yosys): Rocket's sim-only code is dropped."""
    if definition(design):
        return definition(design).get("defines", [])
    return ["SYNTHESIS"] if design in ROCKET_CFG else []


def sources(design):
    if definition(design):
        return [os.path.normpath(os.path.join(ROOT, f)) for f in definition(design)["sources"]]
    if design in ROCKET_CFG:
        c = ROCKET_CFG[design]
        return [f"{RTL}/{design}.v", f"{RTL}/rocket_harness.v", f"{ROCKET}/LitexConfig_{c}.v",
                f"{ROCKET}/LitexConfig_{c}.behav_srams.v", f"{ROCKET}/plusarg_reader.v"]
    if design == "ot_eg":
        return [f"{OT}/ot_eg.v", f"{OT}/ot_core.v"]
    if design.startswith("clksoc"):
        return [f"{RTL}/{design}.v", f"{RTL}/clk_lib.v", f"{RTL}/mdsoc_lib.v", f"{RTL}/picorv32_rand.v", PICO]
    if design.startswith("mdsoc_"):
        txn = [f"{RTL}/d2d_txn.v"] if design.endswith(("_txn", "_lk")) else []
        return [f"{RTL}/{design}.v", f"{RTL}/mdsoc_lib.v"] + txn + [f"{RTL}/picorv32_rand.v", PICO]
    return SOURCES.get(design, [f"{RTL}/{design}.v"])


def inputs(design):
    """The files that decide what is built of a design: its sources and its description."""
    return sources(design) + [f for f in [described(design)] if f]


def reads(design):
    """What the modules of a design read into memories: ({module: [first arguments of its $readmemh and $readmemb]}, [the files that string
    constants of the design name])"""
    if design not in _READ:
        R, S, m = {}, set(), None
        for f in sources(design):
            t = open(f, errors="replace").read()
            S.update(x for x in re.findall(r'"([^"\n]+)"', t) if "." in x or "/" in x)
            if "$readmem" in t:
                t = re.sub(r'("(?:\\.|[^"\\\n])*")|//[^\n]*|/\*.*?\*/', lambda x: x[1] or " ", t, flags=re.S)   # (no comments)
            for x in re.split(r"\bendmodule\b", t) if "$readmem" in t else ():
                m = (re.search(r"\bmodule\s+(\w+)", x) or [0, m])[1]
                R.setdefault(m, []).extend(re.findall(r"\$readmem[hb]\s*\(\s*([^,]+?)\s*,", x))
        _READ[design] = {m: x for m, x in R.items() if x}, sorted(x for x in {os.path.join(ROOT, x) for x in S if len(x) < 250} if os.path.isfile(x))
    return _READ[design]


def netlist(design):
    return os.path.join(NL, design + "_rtl.net")


def has_netlist(design):
    return os.path.exists(netlist(design))


def _header_ports(design):
    """Ports of a META design from its top module's ANSI header (all in domain 0)."""
    src = open(sources(design)[0]).read()
    hdr = re.search(r"module\s+" + design + r"\s*\((.*?)\);", src, re.S).group(1)
    definition(design)
    ins, outs = [], []
    for d, msb, lsb, nm in re.findall(r"(input|output)\s+(?:wire\s+|reg\s+)?(?:\[(\d+):(\d+)\]\s*)?(\w+)", hdr):
        w = int(msb) - int(lsb) + 1 if msb else 1
        (ins.append({"name": nm, "width": w, "domain": 0}) if d == "input" else outs.append([nm, w]))
    m = META[design]
    return ins, outs, list(m["clocks"]), m.get("reset")


def ports(design):
    """Ports in order, with clock and domain information from `hdlpdes info`. A
    transaction-level variant (<base>_txn, same top ports) uses its base design's."""
    if design.endswith("_txn") and not has_netlist(design) and has_netlist(design[:-4]):
        design = design[:-4]
    if design.endswith("_lk") and not has_netlist(design) and has_netlist(design[:-3]):
        # the base design's inputs and domains, plus the extra (pipeline state) outputs
        ins, outs, clocks, reset = ports(design[:-3])
        src = open(sources(design)[0]).read()
        hdr = re.search(r"module\s+" + design + r"\s*\((.*?)\);", src, re.S).group(1)
        have = {o[0] for o in outs}
        for msb, lsb, nm in re.findall(r"output\s+(?:wire\s+)?(?:\[(\d+):(\d+)\]\s*)?(\w+)", hdr):
            if nm not in have:
                outs.append([nm, int(msb) - int(lsb) + 1 if msb else 1])
        return ins, outs, clocks, reset
    if not has_netlist(design):
        return _header_ports(design)
    path = netlist(design)
    info = json.loads(subprocess.run([BIN, "info", path, "--json", "-"], check=True,
                                     capture_output=True, text=True).stdout.strip().splitlines()[-1])
    clocks = [c["name"] for c in info["design"]["clock_list"]]
    dom = info["design"]["input_domains"]
    widths, ins, outs, names = {}, [], [], {}
    reset = None
    for line in open(path):
        t = line.split()
        if not t:
            continue
        if t[0] == "width":
            widths[int(t[1])] = int(t[2])
        elif t[0] == "input":
            n, full = int(t[1]), t[2]
            nm = full.split("[")[0]
            names[n] = nm
            if ins and ins[-1]["name"] == nm:
                ins[-1]["width"] += widths.get(n, 1)
            else:
                ins.append({"name": nm, "width": widths.get(n, 1), "domain": dom.get(full, 0)})
        elif t[0] == "output":
            w = 0
            for c in t[3:]:
                p = c.split(":")
                w += int(p[2]) if len(p) == 3 else widths.get(int(p[0]), 1)
            outs.append([t[1], w])
        elif t[0] == "reset":
            reset = (names[int(t[1])], int(t[2]))
    return ins, outs, clocks, reset


def testbench(design, evals=2):
    """C++ testbench: argv = cycles seed po_file|- ratio0 ratio1 ... (one per clock). The model is evaluated once per clock
    edge. Data inputs change right after their clock has fallen: evals=2 evaluates the edge before that, evals=1 both together
    (if no other clock rises), which is the same if nothing samples an input at that moment (see build; $HDLPDES_EVALS=1 or 2
    overrules it). $HDLPDES_WARM=N: the time, and the number of cycles printed with it, count from cycle N on."""
    ins, outs, clocks, reset = ports(design)
    K = max(len(clocks), 1)
    L = ['#include <algorithm>', '#include <chrono>', '#include <cstdio>', '#include <cstdlib>', '#include <cstdint>',
         '#include <cstring>', f'#include "V{design}.h"', '#include "verilated.h"',
         'static inline uint64_t mix64(uint64_t x) {',
         '  x += 0x9e3779b97f4a7c15ull; x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ull;',
         '  x = (x ^ (x >> 27)) * 0x94d049bb133111ebull; return x ^ (x >> 31); }',
         '#ifdef HDLPDES_STATE', 'void hdlpdes_state(const void* root, FILE* f);   // tools/statecheck.py', '#endif',
         'static uint64_t seed;',
         'static inline uint64_t bits(uint64_t base, unsigned w, uint64_t c) {',
         '  uint64_t v = 0;',
         '  for (unsigned b = 0; b < w;) {',
         '    uint64_t bit = base + b; unsigned off = bit & 63, take = 64 - off < w - b ? 64 - off : w - b;',
         '    uint64_t g = mix64(seed * 0xff51afd7ed558ccdull ^ ((bit >> 6) << 32) ^ c);',
         '    v |= ((g >> off) & (take >= 64 ? ~0ull : ((1ull << take) - 1))) << b; b += take; }',
         '  return v; }',
         'int main(int argc, char** argv) {',
         '  uint64_t cycles = strtoull(argv[1], 0, 10); seed = strtoull(argv[2], 0, 10);',
         '  FILE* po = (argc > 3 && strcmp(argv[3], "-")) ? fopen(argv[3], "w") : nullptr;',
         f'  uint64_t r[{K}], h[{K}], n[{K}];   // per clock: its half period, the number of the current one, the time of its next edge',
         f'  for (int c = 0; c < {K}; c++) {{ r[c] = argc > 4 + c ? strtoull(argv[4 + c], 0, 10) : 1; h[c] = ~0ull; n[c] = 0; }}',
         f'  uint64_t rmax = 1; for (int c = 0; c < {K}; c++) if (r[c] > rmax) rmax = r[c];',
         '  const uint64_t rst0 = 4 * ((rmax + r[0] - 1) / r[0]);',
         f'  const bool two = getenv("HDLPDES_EVALS") ? atoi(getenv("HDLPDES_EVALS")) == 2 : {"true" if evals == 2 else "false"};',
         '  VerilatedContext ctx;',
         f'  V{design} top{{&ctx}};',
         '  uint64_t warm = getenv("HDLPDES_WARM") && !po ? strtoull(getenv("HDLPDES_WARM"), 0, 10) : 0; if (warm >= cycles) warm = 0;',
         '  auto t0 = std::chrono::steady_clock::now();',
         '  const uint64_t T = cycles * 2 * r[0], tw = warm ? warm * 2 * r[0] : ~0ull;',
         f'  for (uint64_t t = 0; t < T; t = {"n[0]" if K == 1 else "std::min({" + ", ".join(f"n[{c}]" for c in range(K)) + "})"}) {{']
    L.append('    if (t == tw) t0 = std::chrono::steady_clock::now();')
    for c in range(K):
        L.append(f'    const bool e{c} = t == n[{c}]; if (e{c}) {{ h[{c}]++; n[{c}] += r[{c}]; }}')
        L.append(f'    const bool up{c} = e{c} && (h[{c}] & 1), down{c} = e{c} && !(h[{c}] & 1);')
    L += ['    if (po && up0) {', '      fprintf(po, "%llu ", (unsigned long long)(h[0] >> 1));']
    for nm, w in outs:
        if w <= 64:
            L.append(f'      for (int b = 0; b < {w}; b++) fputc(\'0\' + (int)(((uint64_t)top.{nm} >> b) & 1), po);')
        else:
            L.append(f'      for (int b = 0; b < {w}; b++) fputc(\'0\' + (int)((top.{nm}[b / 32] >> (b % 32)) & 1), po);')
    L += ['      fputc(\'\\n\', po);', '    }']
    # 1. clock edges (flops sample pre-change data), 2. data inputs of falling domains, and the reset (always on its own)
    for c, nm in enumerate(clocks):
        L.append(f'    if (e{c}) top.{nm} = h[{c}] & 1;')
    if reset:
        L.append(f'    const int rst = (h[0] >> 1) < rst0 ? {reset[1]} : {1 - reset[1]};')
    data = sorted({p["domain"] for p in ins if p["name"] not in clocks and not (reset and p["name"] == reset[0])})
    first = ['t == 0']
    if data:
        first.append(f"(({' || '.join(['two'] + [f'up{c}' for c in range(K) if K > 1])}) && ({' || '.join(f'down{d}' for d in data)}))")
    if reset:
        first.append(f'(down0 && top.{reset[0]} != rst)')
    L.append(f'    if ({" || ".join(first)}) top.eval();')
    base = 0
    for p in ins:
        nm, w, d = p["name"], p["width"], p["domain"]
        if nm in clocks:
            base += w
            continue
        if reset and nm == reset[0]:
            L.append(f'    if (down0) top.{nm} = rst;')
            base += w
            continue
        if w <= 64:
            L.append(f'    if (down{d}) top.{nm} = bits({base}, {w}, h[{d}] >> 1);')
        else:
            L.append(f'    if (down{d}) {{')
            for k in range(0, w, 32):
                L.append(f'      top.{nm}[{k // 32}] = (uint32_t)bits({base + k}, {min(32, w - k)}, h[{d}] >> 1);')
            L.append('    }')
        base += w
    L += ['    top.eval();', '  }',
          '  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();',
          '  printf("{\\"cycles\\": %llu, \\"wall_sec\\": %.6f}\\n", (unsigned long long)(cycles - warm), s);',
          '  if (po) fclose(po);',
          '#ifdef HDLPDES_STATE',
          '  if (const char* e = getenv("HDLPDES_STATE")) { FILE* f = fopen(e, "w"); fputs("=\\n", f); hdlpdes_state(top.rootp, f); fclose(f); }',
          '#endif',
          '  (void)two; top.final(); return 0; }']
    return "\n".join(L) + "\n"


def evals(design, d):
    """How often the testbench has to evaluate the model in the directory d when a clock falls and data inputs change: once if
    logic is triggered by rising edges of input clocks and by the reset only (and by loops that settle: [hybrid]). Otherwise
    twice: something might sample then."""
    clocks, reset = ports(design)[2:]
    ok = {f"posedge {c}" for c in clocks} | ({f"{e} {reset[0]}" for e in ("posedge", "negedge")} if reset else set())
    ev = set()
    for f in os.listdir(d):
        if f.startswith(f"V{design}___024root") and f.endswith(".cpp"):
            for m in re.finditer(r"^\w[^\n]*___dump_triggers__act\([^;{]*\) \{\n.*?^\}\n", open(os.path.join(d, f)).read(), re.S | re.M):
                for x in re.findall(r"trigger index \d+ is active: @\((.*?)\)\\n", m[0]):
                    ev.update(y.strip() for y in x.split(" or "))
    return 1 if ev and all(x in ok or x.startswith("[hybrid] ") for x in ev) else 2


def build(design, threads, noinline=False):
    """noinline: --inline-mult 1, so module instances share code (smaller i-cache footprint)."""
    d = os.path.join(BUILD, f"{design}_t{threads}{'_ni' if noinline else ''}{vtag()}")
    exe = os.path.join(d, f"V{design}")
    srcs = sources(design)
    deps = inputs(design) + [os.path.abspath(__file__)] + ([netlist(design)] if has_netlist(design) else [])
    if os.path.exists(exe) and all(os.path.getmtime(exe) > os.path.getmtime(s) for s in deps):
        return exe
    os.makedirs(d, exist_ok=True)
    tb = os.path.join(d, "tb.cpp")
    open(tb, "w").write(testbench(design))
    cmd = [VERILATOR, "--cc", "--exe", "-j", "4", "-O3", "--x-assign", "fast",
           "--x-initial", "fast", "--noassert", "-Wno-fatal", "-Wno-lint", "-Wno-style",
           "--top-module", design, "--Mdir", d, *MODEL_CFLAGS]
    if threads > 1:
        cmd += ["--threads", str(threads)]
    if noinline:
        cmd += ["--inline-mult", "1"]
    cmd += [f"+define+{x}" for x in defines(design)]
    for more in ([], ["--unroll-count", "1024"]):
        r = subprocess.run(cmd + more + srcs + [tb], capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"verilator build of {design} failed:\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")
        # (again if a loop of more than 64 rounds assigns a memory: as for the partitions, see Split.build in gsplit.py)
        if not re.search(r"\bVl(NbaGeneric|NBACommit)Queue\b", open(os.path.join(d, f"V{design}___024root.h")).read()):
            break
    open(tb, "w").write(testbench(design, evals(design, d)))
    for x in glob.glob(os.path.join(d, "*.verilator_deplist.tmp")):     # (an interrupted make leaves its list of objects behind, and the next adds to it)
        os.remove(x)
    r = subprocess.run(["make", "-s", "-C", d, "-f", f"V{design}.mk", "-j", str(len(os.sched_getaffinity(0))), *MAKE_OPT,
                        "USER_LDFLAGS=-Wl,--whole-archive", "USER_LDLIBS=-Wl,--no-whole-archive", f"V{design}"], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"compiling the Verilator model of {design} failed:\n{r.stdout[-3000:]}\n{r.stderr[-3000:]}")
    return exe


def ratio_args(design, ratios):
    """'clk=2,clk_d1=3' -> per-clock ratios in clock order (TB argv tail)."""
    clocks = ports(design)[2]
    r = dict(x.split("=") for x in ratios.split(",")) if ratios else {}
    return [str(int(r.get(c, 1))) for c in clocks]


def run(exe, cycles, seed=1, po=None, ratios=()):
    args = [exe, str(cycles), str(seed), po or "-"] + list(ratios)
    out = subprocess.run(args, check=True, capture_output=True, text=True).stdout
    return json.loads(out.strip().splitlines()[-1])


def agree(walls, within=0.01):
    """Whether the two fastest of these runs took the same time. What disturbs a run makes it slower, so then neither was
    disturbed, and another run adds nothing."""
    v = sorted(walls)[:2]
    return len(v) == 2 and v[1] <= (1 + within) * v[0]


def repeat(run, most):
    """The results of run(), until two of them agree or there are `most`."""
    res = []
    while len(res) < most and not agree([r["wall_sec"] for r in res]):
        res.append(run())
    return res


def xcheck(design, cycles, seed, ratios=""):
    exe = build(design, 1)
    with tempfile.TemporaryDirectory() as td:
        pv, ph = os.path.join(td, "v.po"), os.path.join(td, "h.po")
        run(exe, cycles, seed, pv, ratio_args(design, ratios))
        subprocess.run([BIN, "sim", netlist(design), "--cycles", str(cycles), "--seed", str(seed),
                        "--po-dump", ph] + (["--clock-ratio", ratios] if ratios else []),
                       check=True, capture_output=True)
        a, b = open(pv).read().splitlines(), open(ph).read().splitlines()
    bad = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    ok = not bad and len(a) == len(b)
    print(f"{design}{' [' + ratios + ']' if ratios else ''}: verilator vs hdlpdes RTL, "
          f"{min(len(a), len(b))} cycles: "
          f"{'MATCH' if ok else f'{len(bad)} mismatching cycles, first {bad[:3]}'}")
    return ok


def bench(design, threads, target, reps, ratios=""):
    res = []
    ra = ratio_args(design, ratios)
    probe = run(build(design, 1), 2000, ratios=ra)
    cycles = max(2000, int(target * 2000 / max(probe["wall_sec"], 1e-6)))
    for t in threads:
        exe = build(design, t)
        walls = [r["wall_sec"] for r in repeat(lambda: run(exe, cycles, ratios=ra), reps)]
        res.append({"design": design, "threads": t, "cycles": cycles, "wall": statistics.median(walls),
                    "walls": walls, "cycles_per_sec": cycles / statistics.median(walls)})
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["xcheck", "bench"])
    ap.add_argument("design")
    ap.add_argument("cycles", nargs="?", type=int, default=2000)
    ap.add_argument("seed", nargs="?", type=int, default=1)
    ap.add_argument("--threads", default="1,4")
    ap.add_argument("--target-sec", type=float, default=0.5)
    ap.add_argument("--reps", type=int, default=3, help="at most so many runs each; no more once two agree within 1%% (default 3)")
    ap.add_argument("--out")
    ap.add_argument("--clock-ratio", default="", help="e.g. clk=2,clk_d1=3 (as for hdlpdes)")
    a = ap.parse_args()
    if a.mode == "xcheck":
        sys.exit(0 if xcheck(a.design, a.cycles, a.seed, a.clock_ratio) else 1)
    rows = bench(a.design, [int(x) for x in a.threads.split(",")], a.target_sec, a.reps, a.clock_ratio)
    for r in rows:
        print(f"{r['design']}: verilator --threads {r['threads']}: {r['cycles_per_sec']:,.0f} cycles/s")
        if a.out:
            with open(a.out, "a") as f:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
