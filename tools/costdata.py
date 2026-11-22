#!/usr/bin/env python3
"""Measurements for partition cost models: profile instance partitions and record, per
partition, what it contains and what it cost (results/cost/<design>.jsonl).

Every record is one partitioned run (4 threads, one partition per core):
  units        instance path -> partition (final numbering), module of each instance
  parts[p]     eval TSC per cycle by kind (edge / fall / comb phase / inputs), evals per
               cycle, idle TSC per cycle, model state bytes, compiled code bytes, boundary
               bits in and out, combinational channel bits, input activity (fraction of
               messages that change a value)
  wall_tsc     TSC cycles per simulated cycle of the whole run

  usage: tools/costdata.py <design> SPEC... [--perturb N --base SPEC --seed S] [--cycles C]
         SPEC: a JSON file {"units": {path: partition}} as written by tools/ipart.py
"""
import argparse
import json
import os
import random
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gsplit  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TSC_HZ = 3.1e9      # i5-3450: invariant TSC at the nominal clock


def code_bytes(sp, p):
    mn = sp.cls[p]
    a = os.path.join(sp.dir, f"obj_{mn}", f"V{mn}__ALL.a")
    out = subprocess.run(["size", "-t", a], capture_output=True, text=True).stdout.strip().splitlines()
    return int(out[-1].split()[0]) if out else None


def perturb(base, n, seed, outdir):
    """n partitions derived from base by moving or swapping 1-3 named instances."""
    rnd = random.Random(seed)
    units = json.load(open(base))["units"]
    names = sorted(units)
    parts = sorted(set(units.values()))
    files = []
    for i in range(n):
        u = dict(units)
        for _ in range(rnd.randint(1, 3)):
            a = rnd.choice(names)
            if rnd.random() < 0.5:
                b = rnd.choice(names)
                u[a], u[b] = u[b], u[a]
            else:
                q = rnd.choice([x for x in parts if x != u[a]])
                if sum(1 for v in u.values() if v == u[a]) > 1:
                    u[a] = q
        f = os.path.join(outdir, f"pert{seed}_{i}.json")
        json.dump({"units": u, "from": os.path.basename(base)}, open(f, "w"), indent=1)
        files.append(f)
    return files


def measure(design, spec, cycles, out):
    sp = gsplit.Split(design, "inst:" + spec)
    if sp.comb_through:
        print(f"{spec}: combinational cycle between partitions, skipped")
        return None
    rows, res = gsplit.profile(sp, cycles, "", sp.k)
    bits_in = {p: 0 for p in range(sp.k)}
    bits_out = {p: 0 for p in range(sp.k)}
    comb_out = {p: 0 for p in range(sp.k)}
    for ch in sp.chans:
        bits_out[ch["src"]] += ch["bits"]
        bits_in[ch["dst"]] += ch["bits"]
        if ch["deps"]:
            comb_out[ch["src"]] += ch["bits"]
    parts = []
    for r in rows:
        p = r["p"]
        act = [(ci, m, c) for ci, m, c in r["inputs_activity"] if m]
        parts.append({k: r[k] for k in ("tsc_per_cycle", "edge", "fall", "comb", "inputs", "evals_per_cycle",
                                         "idle", "state_bytes", "save_tsc")}
                     | {"code_bytes": code_bytes(sp, p), "bits_in": bits_in[p], "bits_out": bits_out[p],
                        "comb_bits_out": comb_out[p],
                        "in_change": sum(c for _, _, c in act) / max(1, sum(m for _, m, _ in act)),
                        "in_activity": act})
    rec = {"design": design, "spec": os.path.relpath(spec, ROOT), "k": sp.k, "cycles": res["cycles"],
           "wall_tsc": res["wall_sec"] * TSC_HZ / res["cycles"],
           "cycles_per_sec": res["cycles"] / res["wall_sec"],
           "units": sp.unit_part, "unit_module": {P: t for P, (t, _) in sp.units.items()}, "parts": parts,
           "chans": [{"src": c["src"], "dst": c["dst"], "bits": c["bits"], "depth": c["depth"]} for c in sp.chans]}
    with open(out, "a") as f:
        f.write(json.dumps(rec) + "\n")
    busy = [q["tsc_per_cycle"] for q in parts]
    print(f"{os.path.basename(spec)}: {rec['cycles_per_sec']:,.0f} cycles/s, wall {rec['wall_tsc']:,.0f} TSC/cycle, "
          f"busy max {max(busy):,.0f} mean {sum(busy) / len(busy):,.0f}", flush=True)
    # the compiled models are large (~0.7 GB per split): keep only what the analysis needs
    for p in range(sp.k):
        subprocess.run(["rm", "-rf", os.path.join(sp.dir, f"obj_{sp.cls[p]}")])
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design")
    ap.add_argument("specs", nargs="*")
    ap.add_argument("--perturb", type=int, default=0)
    ap.add_argument("--base")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--cycles", type=int, default=50000)
    ap.add_argument("--out")
    a = ap.parse_args()
    out = a.out or os.path.join(ROOT, "results", "cost", f"{a.design}.jsonl")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    specs = list(a.specs)
    if a.perturb:
        d = os.path.join(gsplit.BUILD, a.design, "specs")
        specs += perturb(a.base, a.perturb, a.seed, d)
    for s in specs:
        try:
            measure(a.design, s, a.cycles, out)
        except (SystemExit, subprocess.CalledProcessError) as e:
            print(f"{s}: failed ({e})", flush=True)


if __name__ == "__main__":
    main()
