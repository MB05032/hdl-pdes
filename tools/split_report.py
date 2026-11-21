#!/usr/bin/env python3
"""Markdown tables from tools/split_run.py bench rows (JSONL).

usage: tools/split_report.py results/split/sweep.jsonl [...]
One table per clock-ratio setting; one row per design (link latency); columns are
cycles/s relative to single-threaded monolithic Verilator.
"""
import json
import sys
from collections import defaultdict


def main():
    rows = [json.loads(l) for f in sys.argv[1:] for l in open(f) if l.strip()]
    by = defaultdict(lambda: defaultdict(dict))
    cols = []
    for r in rows:
        key = (r["kind"], r["threads"])
        if key not in cols:
            cols.append(key)
        by[r["ratios"]][(r["design"], r["lat"])][key] = r
    label = {("verilator", 1): "Verilator 1T", ("verilator-noinline", 1): "Verilator 1T no-inline"}
    for ratios, designs in by.items():
        print(f"\n### clocks: {ratios or 'all equal'}\n")
        hdr = ["design", "LAT", "Verilator 1T cycles/s"] + [
            label.get(k, f"Verilator {k[1]}T" if k[0] == "verilator" else
                      ("split, 1 thread" if k[1] == 0 else f"split, {k[1]} threads")) for k in cols]
        print("| " + " | ".join(hdr) + " |")
        print("|" + "---|" * len(hdr))
        for (d, lat), rs in sorted(designs.items(), key=lambda x: x[0][1]):
            base = rs[("verilator", 1)]["cycles_per_sec"]
            cells = [d, str(lat), f"{base:,.0f}"]
            for k in cols:
                cells.append(f"{rs[k]['cycles_per_sec'] / base:.2f}×" if k in rs else "–")
            print("| " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
