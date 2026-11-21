#!/usr/bin/env python3
"""Cross-check the sequential kernel against Icarus Verilog.

The hdlpdes netlist is emitted as structural Verilog and driven with the identical
pseudo-random stimulus. Primary outputs are sampled just before every rising clock
edge in both simulators (3-valued, X-initialized) and compared cycle by cycle.

usage: xcheck_iverilog.py <design.net> [cycles] [seed]
"""
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")
M = (1 << 64) - 1


def mix64(x):
    x = (x + 0x9E3779B97F4A7C15) & M
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & M
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & M
    return x ^ (x >> 31)


def load(path):
    nl = {"consts": {}, "inputs": [], "outputs": [], "gates": [], "clock": None, "reset": None}
    for line in open(path):
        f = line.split()
        if not f or f[0].startswith("#"):
            continue
        k = f[0]
        if k == "nets":
            nl["nets"] = int(f[1])
        elif k == "const":
            nl["consts"][int(f[1])] = int(f[2])
        elif k == "input":
            nl["inputs"].append(int(f[1]))
        elif k == "output":
            nl["outputs"].append(int(f[1]))
        elif k == "clock":
            nl["clock"] = int(f[1])
        elif k == "reset":
            nl["reset"] = (int(f[1]), int(f[2]))
        elif k == "g":
            nl["gates"].append((f[1], int(f[2]), [int(x) for x in f[3:]]))
    return nl


def expr(t, i):
    n = [f"n{x}" for x in i]
    return {
        "BUF": lambda: n[0], "NOT": lambda: f"~{n[0]}",
        "AND": lambda: " & ".join(n), "NAND": lambda: f"~({' & '.join(n)})",
        "OR": lambda: " | ".join(n), "NOR": lambda: f"~({' | '.join(n)})",
        "XOR": lambda: " ^ ".join(n), "XNOR": lambda: f"~({' ^ '.join(n)})",
        "ANDNOT": lambda: f"{n[0]} & ~{n[1]}", "ORNOT": lambda: f"{n[0]} | ~{n[1]}",
        "MUX": lambda: f"{n[2]} ? {n[1]} : {n[0]}",
    }[t]()


def main():
    path = sys.argv[1]
    cycles = int(sys.argv[2]) if len(sys.argv) > 2 else 200
    seed = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    nl = load(path)
    flops = {o for t, o, _ in nl["gates"] if t.startswith("DFF")}
    pis = set(nl["inputs"])
    with tempfile.TemporaryDirectory() as td:
        v = os.path.join(td, "dut.v")
        with open(v, "w") as f:
            f.write("`timescale 1ns/1ns\nmodule tb;\n")
            for n in range(nl["nets"]):
                kind = "reg" if (n in flops or n in pis) else "wire"
                f.write(f"{kind} n{n};\n")
            for n, c in nl["consts"].items():
                f.write(f"assign n{n} = 1'b{c};\n")
            for t, o, i in nl["gates"]:
                if t == "DFF":
                    f.write(f"always @(posedge n{i[1]}) n{o} <= n{i[0]};\n")
                elif t == "DFFN":
                    f.write(f"always @(negedge n{i[1]}) n{o} <= n{i[0]};\n")
                else:
                    f.write(f"assign n{o} = {expr(t, i)};\n")
            # stimulus: identical to hp::Stimulus
            f.write("integer c;\ninitial begin\n")
            clk = nl["clock"]
            rst = nl["reset"]
            for c in range(cycles):
                for idx, n in enumerate(nl["inputs"]):
                    if n == clk:
                        f.write(f"  n{n} = 0;\n")
                    elif rst and n == rst[0]:
                        f.write(f"  n{n} = {rst[1] if c < 4 else 1 - rst[1]};\n")
                    else:
                        h = (mix64(((seed * 0xFF51AFD7ED558CCD) & M) ^ ((idx >> 6) << 32) ^ c) >> (idx & 63)) & 1
                        f.write(f"  n{n} = {h};\n")
                f.write(f"  #5 $write(\"{c} \");\n")
                for o in nl["outputs"]:
                    f.write(f"  $write(\"%b\", n{o});\n")
                f.write("  $write(\"\\n\");\n")
                if clk is not None:
                    f.write(f"  n{clk} = 1;\n")
                f.write("  #5;\n")
            f.write("  $finish;\nend\nendmodule\n")
        exe = os.path.join(td, "sim")
        subprocess.run(["iverilog", "-o", exe, v], check=True)
        ref = subprocess.run(["vvp", "-n", exe], capture_output=True, text=True, check=True).stdout
        ref = [l for l in ref.lower().splitlines() if l and l[0].isdigit()]
        dump = os.path.join(td, "po.txt")
        subprocess.run([BIN, "sim", path, "--cycles", str(cycles), "--seed", str(seed), "--xinit",
                        "--po-dump", dump], check=True, capture_output=True)
        ours = [l.strip() for l in open(dump)]
    n = min(len(ref), len(ours))
    bad = [i for i in range(n) if ref[i] != ours[i]]
    xs = sum(l.split()[1].count("x") for l in ours) / max(1, n * len(nl["outputs"]))
    if bad or len(ref) != len(ours):
        i = bad[0] if bad else n
        print(f"MISMATCH {os.path.basename(path)} at cycle {i}:\n iverilog {ref[i] if i < len(ref) else '-'}"
              f"\n hdlpdes  {ours[i] if i < len(ours) else '-'}")
        sys.exit(1)
    print(f"MATCH {os.path.basename(path)}: {n} cycles x {len(nl['outputs'])} outputs "
          f"identical to iverilog ({100 * xs:.1f}% X samples)")


if __name__ == "__main__":
    main()
