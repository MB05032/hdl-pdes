#!/usr/bin/env python3
"""Markdown table from tools/gsplit.py bench rows (JSONL, e.g. tools/gsplit_suite.sh).

usage: tools/gsplit_report.py results/split/gsplit.jsonl
Speedups are relative to single-threaded monolithic Verilator of the same design and
clock ratios. "flow" is rtl (whole instances compiled from source) or netlist.
"""
import collections
import json
import sys


def main():
    rows = [json.loads(l) for f in sys.argv[1:] for l in open(f) if l.strip()]
    mono = {}
    for r in rows:
        if r.get("kind") == "verilator":
            mono.setdefault((r["design"], r.get("ratios", "")), {})[r["threads"]] = r["cycles_per_sec"]
    splits = collections.OrderedDict()
    for r in rows:
        if r.get("kind") == "gsplit":
            key = (r["design"], r.get("ratios", ""), r["partition"])
            splits.setdefault(key, {})[r["threads"]] = r
        elif r.get("kind") == "rejected":
            splits.setdefault((r["design"], "", r["partition"] + " (rejected)"), {})
    print("| design | clocks | partition | flow | k | msgs/cycle | Verilator 1T cycles/s | Verilator best MT "
          "| split 1T | split 2T | split 4T |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for (d, ratios, part), th in splits.items():
        m = mono.get((d, ratios), {})
        base = m.get(1)
        best_mt = max((v for t, v in m.items() if t > 1), default=None)
        name, _, flow = part.rpartition("_") if part.endswith(("_rtl", "_netlist", "_auto")) else (part, "", "")
        any_r = next(iter(th.values()), None)
        flow = any_r.get("flow", flow) if any_r else flow
        cells = [d, ratios or "equal", name, flow, str(any_r["k"]) if any_r else "–",
                 f"{any_r['messages'] / any_r['cycles']:.1f}" if any_r and any_r.get("messages") is not None else "–",
                 f"{base:,.0f}" if base else "–",
                 f"{best_mt / base:.2f}×" if base and best_mt else "–"]
        for t in (1, 2, 4):
            cells.append(f"{th[t]['cycles_per_sec'] / base:.2f}×" if t in th and base else "–")
        print("| " + " | ".join(cells) + " |")


if __name__ == "__main__":
    main()
