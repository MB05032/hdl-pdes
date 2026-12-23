#!/usr/bin/env python3
"""Cross-check the RTL (word-level) model of a design against its gate-level netlist.

Both netlists come from the same Verilog (tools/synth_word.sh vs tools/synth.sh) and
are driven with bit-identical stimulus, so every primary output must agree at every
rising clock edge. The gate-level kernel is itself cross-checked against Icarus
Verilog (tools/xcheck_iverilog.py), so this closes the loop for the RTL kernel.

usage: tools/xcheck_rtl.py <design_rtl.net> <design.net> [cycles] [seed] [clock-ratios]
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")


def output_names(path):
    """Bit-level output names, in PO-dump order."""
    widths, names, word = {}, [], False
    for line in open(path):
        t = line.split()
        if not t:
            continue
        if t[0] == "hdlpdes-netlist":
            word = t[1] == "2"
        elif t[0] == "width":
            widths[int(t[1])] = int(t[2])
        elif t[0] == "output" and not word:
            names.append(t[2])
        elif t[0] == "output" and word:
            w = 0
            for c in t[3:]:
                p = c.split(":")
                w += int(p[2]) if len(p) == 3 else widths.get(int(p[0]), 1)
            names += [t[1]] if w == 1 else [f"{t[1]}[{i}]" for i in range(w)]
    return names


def dump(path, cycles, seed, ratios=""):
    with tempfile.NamedTemporaryFile("r", suffix=".po") as f:
        subprocess.run([BIN, "sim", path, "--cycles", str(cycles), "--seed", str(seed),
                        "--po-dump", f.name] + (["--clock-ratio", ratios] if ratios else []),
                       check=True, capture_output=True)
        return [l.split()[1] if len(l.split()) > 1 else "" for l in f.read().splitlines()]


def main():
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    rtl, gate = sys.argv[1], sys.argv[2]
    cycles = int(sys.argv[3]) if len(sys.argv) > 3 else 500
    seed = int(sys.argv[4]) if len(sys.argv) > 4 else 1
    ratios = sys.argv[5] if len(sys.argv) > 5 else ""
    rn, gn = output_names(rtl), output_names(gate)
    if rn != gn:
        sys.exit(f"output lists differ:\n rtl  {rn[:8]}...\n gate {gn[:8]}...")
    r, g = dump(rtl, cycles, seed, ratios), dump(gate, cycles, seed, ratios)
    if not r or len(r) != len(g):       # (zip would compare the common part, or nothing, and report MATCH)
        sys.exit(f"dumps differ in length: {len(r)} cycles from {os.path.basename(rtl)}, "
                 f"{len(g)} from {os.path.basename(gate)}")
    bad = 0
    for cyc, (a, b) in enumerate(zip(r, g)):
        if a != b:
            diff = [rn[i] for i in range(len(a)) if a[i] != b[i]]
            if bad < 5:
                print(f"cycle {cyc}: {len(diff)} outputs differ: {' '.join(diff[:6])}")
            bad += 1
    n = min(len(r), len(g))
    print(f"{os.path.basename(rtl)} vs {os.path.basename(gate)}: {n} cycles x {len(rn)} outputs, "
          f"{'MATCH' if bad == 0 else f'{bad} mismatching cycles'}")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
