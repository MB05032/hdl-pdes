#!/usr/bin/env python3
"""Measured local search over instance partitions: perturb the best partition so far
(move named instances out of the busiest partition into the least busy one, or random
moves and swaps), measure each candidate with tools/costdata.py (which also records it
for the cost models), keep it if it is faster beyond the measurement noise.

This is a search driven by measurement, not by a model: it finds good partitions for
the record and supplies varied training data to tools/costmodel.py.

usage: tools/search.py <design> <start spec> [--hours H] [--seed S] [--accept 0.025]
"""
import argparse
import json
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import costdata  # noqa: E402
import gsplit  # noqa: E402


def neighbour(units, rec, rnd):
    """A perturbed copy of units (instance path -> partition, spec numbering). rec: the
    measurement of units (its unit_part numbering may differ: map through it)."""
    u = dict(units)
    names = sorted(u)
    parts = sorted(set(u.values()))
    busy = None
    if rec:
        # measured busy time per spec partition (final numbering -> spec numbering)
        busy = {}
        for P, q in u.items():
            fp = rec["units"].get(P)
            if fp is not None:
                busy[q] = rec["parts"][fp]["tsc_per_cycle"]
    for _ in range(rnd.choice([1, 1, 2])):
        r = rnd.random()
        if busy and len(busy) == len(parts) and r < 0.6:
            hi = max(busy, key=busy.get)
            lo = min(busy, key=busy.get)
            cand = [P for P in names if u[P] == hi]
            if len(cand) > 1:
                u[rnd.choice(cand)] = lo
                continue
        a = rnd.choice(names)
        if r < 0.8:
            b = rnd.choice(names)
            u[a], u[b] = u[b], u[a]
        else:
            q = rnd.choice([x for x in parts if x != u[a]])
            if sum(1 for v in u.values() if v == u[a]) > 1:
                u[a] = q
    return u


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("start")
    ap.add_argument("--hours", type=float, default=4.0)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--accept", type=float, default=0.025, help="relative gain needed to accept (noise)")
    ap.add_argument("--cycles", type=int, default=50000)
    a = ap.parse_args()
    rnd = random.Random(a.seed)
    out = os.path.join(costdata.ROOT, "results", "cost", f"{a.design}.jsonl")
    log = os.path.join(costdata.ROOT, "results", "cost", f"{a.design}_search.jsonl")
    sd = os.path.join(gsplit.BUILD, a.design, "specs")
    units = json.load(open(a.start))["units"]
    best = costdata.measure(a.design, a.start, a.cycles, out)
    best_spec = a.start
    t_end = time.time() + 3600 * a.hours
    i = repeats = 0
    seen = {json.dumps(units, sort_keys=True)}
    while time.time() < t_end:
        u = neighbour(units, best, rnd)
        key = json.dumps(u, sort_keys=True)
        if key in seen:
            repeats += 1
            if repeats == 10000:
                print("no untried neighbour found, stopping early", flush=True)
                break
            continue
        repeats = 0
        seen.add(key)
        f = os.path.join(sd, f"s{a.seed}_{i:03d}.json")
        i += 1
        json.dump({"units": u, "from": os.path.basename(best_spec)}, open(f, "w"), indent=1)
        try:
            rec = costdata.measure(a.design, f, a.cycles, out)
        except (SystemExit, Exception) as e:          # noqa: BLE001 (keep searching)
            print(f"{f}: failed ({e})", flush=True)
            continue
        if rec is None:
            continue
        acc = rec["cycles_per_sec"] > best["cycles_per_sec"] * (1 + a.accept)
        if acc:   # confirm: noise is a few percent, so measure again
            rec2 = costdata.measure(a.design, f, a.cycles, out)
            acc = rec2 is not None and min(rec["cycles_per_sec"], rec2["cycles_per_sec"]) > best["cycles_per_sec"]
            if acc:
                rec = rec2 if rec2["cycles_per_sec"] < rec["cycles_per_sec"] else rec
        with open(log, "a") as fh:
            fh.write(json.dumps({"spec": os.path.relpath(f, costdata.ROOT), "cycles_per_sec": rec["cycles_per_sec"],
                                 "best": best["cycles_per_sec"], "accepted": acc}) + "\n")
        if acc:
            units, best, best_spec = u, rec, f
            print(f"  accepted {os.path.basename(f)}: {best['cycles_per_sec']:,.0f} cycles/s", flush=True)
    print(f"best: {best_spec} {best['cycles_per_sec']:,.0f} cycles/s")


if __name__ == "__main__":
    main()
