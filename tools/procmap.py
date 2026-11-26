#!/usr/bin/env python3
"""Topology-aware mapping of partitions to processes / machines (phase 4).

Reads a tools/gsplit.py profile log (per partition: busy TSC per cycle; per input
channel: sender, phase depth, width, fraction of messages that change a value) and
chooses HDLPDES_PROCS for M processes:

  * a channel at a combinational phase (depth > 0, or level > 0) between processes puts
    a network round trip inside a cycle: heavily penalized, so such pairs stay together;
  * other cross-process channels cost one message per cycle (a 24-byte header) plus their
    value traffic (changes x width);
  * the processes' busy time is balanced (the slowest process sets the pace).

Exhaustive over all assignments (k partitions, M processes; fine for k <= 8).

usage: tools/procmap.py PROFILE_LOG --procs M [--comb-penalty 1e6] [--alpha 1.0]
"""
import argparse
import itertools
import re


def parse(path):
    busy, chans, p = {}, [], None
    for ln in open(path):
        m = re.match(r"\s+p(\d+):\s+([\d,]+) TSC/cycle", ln)
        if m:
            p = int(m[1])
            busy[p] = float(m[2].replace(",", ""))
            continue
        m = re.match(r"\s+ch(\d+) p(\d+) d(\d+) (\d+)b: ([\d.]+)%", ln)
        if m and p is not None:
            chans.append({"dst": p, "src": int(m[2]), "depth": int(m[3]), "bits": int(m[4]),
                          "chg": float(m[5]) / 100})
    return busy, chans


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("profile")
    ap.add_argument("--procs", type=int, required=True)
    ap.add_argument("--comb-penalty", type=float, default=1e6, help="cost of a combinational channel across processes")
    ap.add_argument("--alpha", type=float, default=1.0, help="weight of traffic (bytes per cycle) against busy TSC")
    a = ap.parse_args()
    busy, chans = parse(a.profile)
    k = len(busy)
    best = None
    for asg in itertools.product(range(a.procs), repeat=k):
        if asg[0] != 0 or len(set(asg)) != a.procs:
            continue                       # symmetry; every process used
        load = [0.0] * a.procs
        for p, q in enumerate(asg):
            load[q] += busy[p]
        cross, comb, nbytes = 0, 0, 0.0
        for ch in chans:
            if ch["src"] == ch["dst"] or asg[ch["src"]] == asg[ch["dst"]]:
                continue
            cross += 1
            nbytes += 24 + ch["chg"] * 8 * ((ch["bits"] + 63) // 64)
            if ch["depth"] > 0:
                comb += 1
        cost = max(load) + a.alpha * nbytes + a.comb_penalty * comb
        if best is None or cost < best[0]:
            best = (cost, asg, load, cross, comb, nbytes)
    cost, asg, load, cross, comb, nbytes = best
    print(f"HDLPDES_PROCS={','.join(map(str, asg))}")
    print(f"  process loads {', '.join(f'{x / 1e3:,.0f}k' for x in load)} TSC/cycle; {cross} channels cross "
          f"({comb} combinational), ~{nbytes:,.0f} bytes per cycle")


if __name__ == "__main__":
    main()
