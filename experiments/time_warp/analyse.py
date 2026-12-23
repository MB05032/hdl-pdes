"""Analyse and build a split once, and save what twgen.py needs: analyse.py DESIGN inst:SPEC.json OUT.pkl [XCHECK_CYCLES]
Set HDLPDES_VERILATOR (5.050 or later) and HDLPDES_NBAGATE=1. Results of _schedule and _lookahead are stored; attributes
over 60 MB are left out."""
import sys, os, pickle, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools"))
import gsplit  # noqa: E402

design, spec, out = sys.argv[1:4]
t0 = time.time()
sp = gsplit.Split(design, spec, None, "auto", True, False, 0.02)
exe = sp.build()
print(f"built {exe} in {time.time() - t0:.0f} s", flush=True)
d, big = {}, []
for k, v in sp.__dict__.items():
    try:
        b = pickle.dumps(v)
    except Exception as e:
        big.append((k, repr(e)[:80]))
        continue
    if len(b) > 60e6:
        big.append((k, len(b)))
    else:
        d[k] = v
sched = {p: sp._schedule(p) for p in range(sp.k)}
pickle.dump({"attrs": d, "sched": sched, "la": sp._lookahead(), "runtime": sp.runtime()}, open(out, "wb"))
print("saved", out, "without", big, flush=True)
if len(sys.argv) > 4:
    print("equal to monolithic Verilator:", gsplit.xcheck(sp, int(sys.argv[4]), 1, "", [sp.k]))
