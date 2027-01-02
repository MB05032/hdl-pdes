#!/usr/bin/env python3
"""The speed of built simulators side by side, in as few runs as that takes (a benchmark holds the whole machine).

  tools/speed.py DESIGN [FROM:]TO SIMULATOR ... [--build] [--within 1] [--most 5] [--clock-ratio clk=2,...] [--out FILE]

SIMULATOR is [NAME=]mono:THREADS, monolithic Verilator ([NAME=]mono:FILE: the program of such a model, made with another version of
Verilator for example), or [NAME=]DIR[:THREADS[:GATE]], a split that tools/gsplit.py or tools/autosplit.py built (default: a thread
per partition; HDLPDES_NBAGATE=1). The first one is what the others are compared with.

All run the same TO cycles, in turns. The time counts from cycle FROM on, in the same run, so the boot of a chip needs no runs of
its own that are subtracted later. A simulator is done when its two fastest runs agree within --within percent, after --most runs at the
latest; the mean of these two counts. In 163 series of runs from this project's history that rule takes a quarter less time than three to five runs
each, and moves the result by 0.2% (median; 0.6% at the 90th percentile).

--build builds the monolithic models that are missing and stops: do that before the machine is quiet, not in the benchmark."""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import verilator_ref as vr  # noqa: E402


def simulator(design, x):
    """(name, function that returns the executable, its number of threads for the command line, HDLPDES_NBAGATE)"""
    name, _, y = x.rpartition("=") if "=" in x else ("", "", x)
    a = y.split(":")
    if a[0] == "mono" and os.path.isfile(a[-1]):
        return name or os.path.basename(os.path.dirname(os.path.abspath(a[1]))), lambda: a[1], [], "0"
    if a[0] == "mono":
        th = int(a[1]) if len(a) > 1 else 1
        return name or f"verilator, {th} thread{'s' * (th > 1)}", lambda: vr.build(design, th), [], "0"
    exe = a[0] if os.path.isfile(a[0]) else os.path.join(a[0], "Vsplit")
    if not os.path.exists(exe):
        sys.exit(f"{exe}: no built split")
    th = a[1] if len(a) > 1 and a[1] else "1024"            # (it takes no more than one per partition)
    return name or os.path.basename(os.path.dirname(os.path.abspath(exe))), lambda: exe, [th], a[2] if len(a) > 2 else "1"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("window")
    ap.add_argument("simulators", nargs="+")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--within", type=float, default=1.0)
    ap.add_argument("--most", type=int, default=5)
    ap.add_argument("--clock-ratio", default="")
    ap.add_argument("--out")
    a = ap.parse_args()
    lo, hi = (int(x) for x in a.window.rpartition(":")[::2] if x) if ":" in a.window else (0, int(a.window))
    S = [simulator(a.design, x) for x in a.simulators]
    t0 = time.time()
    exes = [s[1]() for s in S]
    if time.time() - t0 > 5 and not a.build:
        print(f"(built what was missing first, {time.time() - t0:.0f} s: use --build for that, before the machine is yours alone)", flush=True)
    if a.build:
        return
    if len(os.sched_getaffinity(0)) < os.cpu_count():
        print(f"warning: only {len(os.sched_getaffinity(0))} of {os.cpu_count()} CPUs are free for this. Benchmarks need the whole machine", file=sys.stderr)
    runs = [[] for _ in S]

    def one(i):
        cmd = [exes[i], str(hi), "1", "-", *S[i][2], *vr.ratio_args(a.design, a.clock_ratio)]
        r = subprocess.run(cmd, capture_output=True, text=True, env=dict(os.environ, HDLPDES_WARM=str(lo), HDLPDES_NBAGATE=S[i][3]))
        if r.returncode:
            sys.exit(f"{S[i][0]} failed ({r.returncode}): {r.stderr[-500:]}")
        r = json.loads(r.stdout.strip().splitlines()[-1])
        if r["cycles"] != hi - lo:
            sys.exit(f"{exes[i]} timed {r['cycles']} cycles instead of {hi - lo}: built by an older version of these tools")
        runs[i].append(r["wall_sec"])
    while todo := [i for i in range(len(S)) if len(runs[i]) < a.most and not vr.agree(runs[i], a.within / 100)]:
        for i in todo:
            one(i)
    rate = [(hi - lo) / statistics.mean(sorted(v)[:2]) for v in runs]
    w = max(len(s[0]) for s in S)
    for s, v, x in zip(S, runs, rate):
        v2 = sorted(v)[:2]
        print(f"{s[0]:{w}}  {x:12,.0f} cycles/s  {x / rate[0]:6.2f}x   {len(v)} run{'s' * (len(v) > 1)}, two within {100 * (v2[-1] / v2[0] - 1):.1f}%"
              + ("" if vr.agree(v, a.within / 100) else "  NOT QUIET"), flush=True)
    if a.out:
        with open(a.out, "a") as f:
            for s, e, v, x in zip(S, exes, runs, rate):
                f.write(json.dumps({"design": a.design, "from": lo, "to": hi, "name": s[0], "exe": e, "threads": s[2], "gate": s[3], "walls": v,
                                    "cycles_per_sec": x, "ratios": a.clock_ratio, "when": time.strftime("%F %T")}) + "\n")


if __name__ == "__main__":
    main()
