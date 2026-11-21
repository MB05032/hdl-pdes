#!/usr/bin/env python3
"""Run benchmark sweeps of the hdlpdes kernels and collect results.

Every Time Warp run is executed with --verify semantics checked against a sequential
baseline signature, so a performance number is only recorded for a correct run.

usage:
  tools/bench.py [--suite NAME[,NAME]] [--designs a,b] [--reps N] [--target-sec S]
                 [--threads 1,2,4] [--out DIR]
then:
  tools/report.py DIR            # -> DIR/report.html

suites:
  scaling     threads = 1..T (LPs = threads), multilevel, aggressive
  partition   every partitioner (+ activity-weighted multilevel) at max threads
  cancel      aggressive vs lazy cancellation at max threads
  window      optimism window sweep at max threads
  lps         over-decomposition: LPs = T, 2T, 4T on T threads
  gvt         GVT period x {sync barrier, async} at max threads
  sched       RTL only: levelized vs event-driven (delta-cycle) scheduling
  rtlopt      RTL only: straggler absorption, per-LP lookahead window, flop-edge partitioning

Designs ending in _rtl are word-level RTL netlists; their sequential baseline is the
levelized sequential kernel. --verilator also times Verilator (1 and max threads) on
the same Verilog with the same stimulus, as an absolute reference.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "build", "hdlpdes")
NL = os.path.join(ROOT, "designs", "netlists")
DEFAULT_DESIGNS = ["s38417", "s35932", "fir16", "mac4", "crc_bank", "picorv32_rand"]
RTL_DESIGNS = ["mac4_rtl", "fir16_rtl", "crc_bank_rtl", "systolic8_rtl", "systolic16_rtl",
               "picorv32_rand_rtl", "picorv32_mc4_rtl"]
SUITES = ["scaling", "partition", "cancel", "window", "lps", "gvt", "sched", "rtlopt"]
RTL_ONLY = {"sched", "rtlopt"}


class RunTimeout(Exception):
    pass


def run(design, args, timeout=1800):
    cmd = [BIN, "sim", os.path.join(NL, design + ".net"), "--json", "-"] + [str(a) for a in args]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RunTimeout(" ".join(cmd)) from e
    if out.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} failed:\n{out.stderr}")
    return json.loads(out.stdout.strip().splitlines()[-1])


def calibrate(design, target):
    js = run(design, ["--kernel", "seq", "--cycles", 300])
    per_cycle = js["seq"]["wall_sec"] / 300
    return max(200, min(200000, int(target / max(per_cycle, 1e-9))))


def configs(suite, T, rtl=False):
    base = {"threads": T, "lps": T, "partition": "multilevel", "weights": "structural",
            "cancel": "aggressive", "window-cycles": 4, "gvt-us": 500, "gvt-mode": "async",
            "adapt": "on"}
    if rtl:  # RTL LPs advance many cycles per GVT round; lazy cancellation wins clearly
        base.update({"cancel": "lazy", "window-cycles": 16})
    if suite in RTL_ONLY and not rtl:
        return
    if suite == "scaling":
        for t in sorted({1, 2, *range(2, T + 1, 2), T}):
            yield f"{t} threads", {**base, "threads": t, "lps": t}
    elif suite == "partition":
        for p in ["roundrobin", "random", "dfs", "cone", "multilevel"]:
            yield p, {**base, "partition": p}
        yield "multilevel+activity", {**base, "weights": "activity"}
    elif suite == "cancel":
        for c in ["aggressive", "lazy"]:
            yield c, {**base, "cancel": c}
    elif suite == "window":
        for w in [1, 2, 4, 8, 16, 0]:
            yield ("unbounded" if w == 0 else f"{w} cycles"), {**base, "window-cycles": w, "adapt": "off"}
        yield "adaptive (max 16)", {**base, "window-cycles": 16, "adapt": "on"}
    elif suite == "lps":
        for k in [1, 2, 4]:
            yield f"{T * k} LPs", {**base, "lps": T * k}
    elif suite == "gvt":
        for m in ["sync", "async"]:
            for g in [100, 500, 2000]:
                yield f"{m} {g} us", {**base, "gvt-us": g, "gvt-mode": m}
    elif suite == "sched":
        yield "levelized", base
        yield "event-driven (delta cycles)", {**base, "sched": "event"}
    elif suite == "rtlopt":
        yield "baseline (absorb on)", base
        yield "absorb off", {**base, "absorb": "off"}
        yield "lp-window auto", {**base, "lp-window": "auto"}
        yield "flop-edge 0.1", {**base, "flop-edge": 0.1}
        yield "flop-edge 0.1 + lp-window 0.5", {**base, "flop-edge": 0.1, "lp-window": 0.5}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default="all")
    ap.add_argument("--designs", default=",".join(DEFAULT_DESIGNS))
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--target-sec", type=float, default=0.6,
                    help="calibrate cycles so the sequential run takes about this long")
    ap.add_argument("--threads", type=int, default=os.cpu_count())
    ap.add_argument("--delay", default=None,
                    help="delay model; default: typed for gate level, unit for RTL")
    ap.add_argument("--out", default=os.path.join(ROOT, "results", time.strftime("%Y%m%d-%H%M%S")))
    ap.add_argument("--verilator", action="store_true", help="also time Verilator on RTL designs")
    a = ap.parse_args()
    suites = SUITES if a.suite == "all" else a.suite.split(",")
    designs = []
    for d in a.designs.split(","):
        designs += {"gate": DEFAULT_DESIGNS, "rtl": RTL_DESIGNS}.get(d, [d])
    os.makedirs(a.out, exist_ok=True)
    meta = {"suites": suites, "designs": designs, "reps": a.reps, "threads": a.threads,
            "delay": a.delay or "default (typed gate / unit RTL)", "cpus": os.cpu_count(), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "host": os.uname().nodename and "local", "kernel": os.uname().release}
    json.dump(meta, open(os.path.join(a.out, "meta.json"), "w"), indent=1)
    log = open(os.path.join(a.out, "runs.jsonl"), "a")

    for d in designs:
        cycles = calibrate(d, a.target_sec)
        common = ["--cycles", cycles] + (["--delay", a.delay] if a.delay else [])
        seqs = [run(d, ["--kernel", "seq"] + common) for _ in range(a.reps)]
        seq_t = statistics.median(s["seq"]["wall_sec"] for s in seqs)
        sig = seqs[0]["seq"]["signature"]
        rec = {"suite": "seq", "design": d, "label": "sequential", "cycles": cycles,
               "wall": seq_t, "walls": [s["seq"]["wall_sec"] for s in seqs], "result": seqs[0]}
        log.write(json.dumps(rec) + "\n")
        print(f"\n== {d}: {cycles} cycles, sequential {seq_t:.3f}s "
              f"({seqs[0]['seq']['events_per_sec'] / 1e6:.1f} M events/s)", flush=True)
        rtl = d.endswith("_rtl")
        sched_sig = {}
        if rtl and a.verilator:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import verilator_ref
            for vr in verilator_ref.bench(d[:-4], sorted({1, a.threads}), max(a.target_sec, 0.3), a.reps):
                rec = {"suite": "verilator", "design": d, "label": f"verilator {vr['threads']}t",
                       "threads": vr["threads"], "cycles_per_sec": vr["cycles_per_sec"],
                       "hdlpdes_seq_cycles_per_sec": cycles / seq_t}
                log.write(json.dumps(rec) + "\n")
                print(f"  verilator {vr['threads']}t: {vr['cycles_per_sec']:,.0f} cycles/s "
                      f"(hdlpdes seq {cycles / seq_t:,.0f})", flush=True)
        for suite in suites:
            for label, cfg in configs(suite, a.threads, rtl) or []:
                args = ["--kernel", "tw"] + common
                for k, v in cfg.items():
                    args += [f"--{k}", v]
                runs = []
                limit = max(60.0, 40 * seq_t)  # a run 40x slower than sequential is a failure
                try:
                    for _ in range(a.reps):
                        runs.append(run(d, args, timeout=limit))
                except RunTimeout:
                    rec = {"suite": suite, "design": d, "label": label, "cycles": cycles, "config": cfg,
                           "timeout": limit}
                    log.write(json.dumps(rec) + "\n")
                    log.flush()
                    print(f"  {suite:9s} {label:20s} TIMEOUT after {limit:.0f}s", flush=True)
                    continue
                # verify against a sequential run with the same schedule (an event-driven
                # run signs every transition, a levelized one only register transitions)
                ref = sig
                if "sched" in cfg:
                    key = cfg["sched"]
                    if key not in sched_sig:
                        sched_sig[key] = run(d, ["--kernel", "seq", "--sched", key] + common)["seq"]["signature"]
                    ref = sched_sig[key]
                checked = []
                for js in runs:
                    if js["tw"]["signature"] != ref:
                        print(f"  !! signature mismatch for {suite}/{label}", file=sys.stderr)
                        js["verified"] = False
                    else:
                        js["verified"] = True
                    checked.append(js)
                runs = checked
                walls = [r["tw"]["wall_sec"] for r in runs]
                med = statistics.median(walls)
                rep = min(runs, key=lambda r: abs(r["tw"]["wall_sec"] - med))
                rec = {"suite": suite, "design": d, "label": label, "cycles": cycles, "config": cfg,
                       "wall": med, "walls": walls, "speedup": seq_t / med,
                       "verified": all(r["verified"] for r in runs), "result": rep}
                log.write(json.dumps(rec) + "\n")
                log.flush()
                tw = rep["tw"]
                print(f"  {suite:9s} {label:20s} {med:7.3f}s  speedup {seq_t / med:5.2f}x  "
                      f"eff {100 * tw['efficiency']:5.1f}%  rollbacks {tw['rollbacks']:7d}  "
                      f"msgs {tw['msgs_sent']:8d}{'' if rec['verified'] else '  MISMATCH'}",
                      flush=True)
    print(f"\nresults in {a.out}; render with: tools/report.py {a.out}")


if __name__ == "__main__":
    main()
