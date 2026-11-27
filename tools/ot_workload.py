#!/usr/bin/env python3
"""Earl Grey benchmark workloads: build, select, and decode their UART output.

The simulators (monolithic Verilator and every gsplit partition) read the boot ROM image
build/ot/rom.scr.39.vmem with $readmemh at startup, so switching the workload means only
replacing that file; no model is rebuilt.

  tools/ot_workload.py build            build every designs/ot/sw/wl/*.c (and the original
                                        designs/ot/sw/main.c as "base") into
                                        build/ot/wl/<name>.scr.39.vmem
  tools/ot_workload.py use NAME         copy that image to build/ot/rom.scr.39.vmem
  tools/ot_workload.py current          which image is installed
  tools/ot_workload.py uart PO_FILE     decode uart_tx from a testbench output file
                                        (one line per cycle: "<cycle> <output bits>")
"""
import filecmp
import glob
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gen_ot  # noqa: E402

WL = os.path.join(gen_ot.SW, "wl")
OUT = os.path.join(gen_ot.OUT, "wl")
ROM = os.path.join(gen_ot.OUT, "rom.scr.39.vmem")
CFLAGS = ["-march=rv32imc_zicsr", "-mabi=ilp32", "-O2", "-ffreestanding", "-nostdlib", "-fno-builtin", "-Wall"]


def build():
    os.makedirs(OUT, exist_ok=True)
    py = os.path.join(gen_ot.VENV, "bin", "python")
    env = dict(os.environ, PYTHONPATH=f"{gen_ot.SRC}:{gen_ot.SRC}/hw/ip/rom_ctrl/util")
    srcs = {"base": os.path.join(gen_ot.SW, "main.c")}
    srcs.update({os.path.splitext(os.path.basename(c))[0]: c for c in sorted(glob.glob(os.path.join(WL, "*.c")))})
    for name, c in srcs.items():
        elf = os.path.join(OUT, f"{name}.elf")
        img = os.path.join(OUT, f"{name}.scr.39.vmem")
        deps = [c, os.path.join(gen_ot.SW, "crt0.S"), os.path.join(gen_ot.SW, "link.ld"), os.path.join(WL, "ot.h")]
        if gen_ot.stale(elf, deps):
            subprocess.run(["riscv64-unknown-elf-gcc", *CFLAGS, f"-I{WL}", "-T", os.path.join(gen_ot.SW, "link.ld"),
                            "-o", elf, os.path.join(gen_ot.SW, "crt0.S"), c], check=True)
        if gen_ot.stale(img, [elf]):
            subprocess.run([py, f"{gen_ot.SRC}/hw/ip/rom_ctrl/util/scramble_image.py",
                            f"{gen_ot.SRC}/hw/top_earlgrey/data/autogen/top_earlgrey.gen.hjson", elf, img],
                           env=env, check=True)
        size = subprocess.run(["riscv64-unknown-elf-size", elf], capture_output=True, text=True).stdout.split("\n")[1]
        print(f"{name:8s} {size.split()[0]:>6s} bytes text -> {img}")


def current():
    for img in sorted(glob.glob(os.path.join(OUT, "*.scr.39.vmem"))):
        if filecmp.cmp(img, ROM, shallow=False):
            return os.path.basename(img).split(".")[0]
    return None


def use(name):
    img = os.path.join(OUT, f"{name}.scr.39.vmem")
    if not os.path.exists(img):
        sys.exit(f"no image {img}; run build first")
    if current() is None and os.path.exists(ROM):
        sys.exit(f"{ROM} matches no built workload; refusing to overwrite it")
    shutil.copyfile(img, ROM + ".tmp")
    os.replace(ROM + ".tmp", ROM)
    print(f"installed {name}")


def uart(po, col=0):
    """uart_tx is the first output port (bit 0 of the output field). 8N1, idle high; the
    bit period is measured from the shortest low pulse."""
    v = []
    for ln in open(po):
        p = ln.split()
        if len(p) == 2:
            v.append(p[1][col] == "1")
    runs, i = [], 0
    while i < len(v):
        j = i
        while j < len(v) and v[j] == v[i]:
            j += 1
        runs.append((v[i], i, j - i))
        i = j
    lows = [n for b, s, n in runs if not b and s > 0 and n >= 8]
    if not lows:
        return [], 0
    m = min(lows)
    near = [n for n in lows if n <= 1.5 * m]
    T = sum(near) / len(near)
    out, t = [], 0
    while t < len(v):
        if v[t]:
            t += 1
            continue
        c = 0
        for k in range(8):
            if v[min(len(v) - 1, int(t + T * (1.5 + k)))]:
                c |= 1 << k
        out.append((t, chr(c)))
        t = int(t + T * 9.5)
    return out, T


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "build":
        build()
    elif cmd == "use":
        use(sys.argv[2])
    elif cmd == "current":
        print(current())
    elif cmd == "uart":
        out, T = uart(sys.argv[2])
        lines, cur, t0 = [], "", None
        for t, ch in out:
            if t0 is None:
                t0 = t
            if ch == "\n":
                lines.append((t0, cur))
                cur, t0 = "", None
            else:
                cur += ch
        print(f"bit period {T} cycles, {len(lines)} lines")
        for t, s in lines:
            print(f"{t:>9} {s}")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
