#!/usr/bin/env python3
"""Topology-aware mapping of partitions to processes / machines (phase 4).

Reads a tools/gsplit.py profile log (per partition: busy TSC per cycle; per input
channel: sender, phase, width, fraction of messages that change a value, whether the
receiver waits for it in the time step it is sent in) and chooses HDLPDES_PROCS for M
processes:

  * a "same-step" channel (it feeds a combinational path or logic on a derived clock in the
    receiver) between processes adds a network latency to the time step: heavily penalized,
    so such pairs stay together;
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
        m = re.match(r"\s+ch(\d+) p(\d+)(?: l(-?\d+))? d(\d+) (\d+)b: ([\d.]+)%( same-step)?", ln)
        if m and p is not None:
            # logs without the level (before 2026-12-22) do not mark same-step channels:
            # take the ones at a combinational phase
            same = bool(m[7]) if m[3] is not None else int(m[4]) > 0
            chans.append({"dst": p, "src": int(m[2]), "same": same, "bits": int(m[5]), "chg": float(m[6]) / 100})
    return busy, chans


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("profile")
    ap.add_argument("--procs", type=int, required=True)
    ap.add_argument("--comb-penalty", type=float, default=1e6, help="cost of a same-step channel across processes")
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
        cross, same, nbytes = 0, 0, 0.0
        for ch in chans:
            if ch["src"] == ch["dst"] or asg[ch["src"]] == asg[ch["dst"]]:
                continue
            cross += 1
            nbytes += 24 + ch["chg"] * 8 * ((ch["bits"] + 63) // 64)
            same += ch["same"]
        cost = max(load) + a.alpha * nbytes + a.comb_penalty * same
        if best is None or cost < best[0]:
            best = (cost, asg, load, cross, same, nbytes)
    cost, asg, load, cross, same, nbytes = best
    print(f"HDLPDES_PROCS={','.join(map(str, asg))}")
    print(f"  process loads {', '.join(f'{x / 1e3:,.0f}k' for x in load)} TSC/cycle; {cross} channels cross "
          f"({same} same-step), ~{nbytes:,.0f} bytes per cycle")


if __name__ == "__main__":
    main()
