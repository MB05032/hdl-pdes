"""Waiting against prediction between two emulated machines: bench.py earlgrey|rocket [quick]

Appends one JSON line per configuration to data/<set>.jsonl (quick: a functional test, nothing is written).
Build first (build.sh), and run it with the machine to yourself: every thread spins. A run during which other processes
used more than 4% of the machine is repeated, at most twice. Runs of one split and length must end in the same state."""
import hashlib
import json
import os
import resource
import statistics
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(ROOT, "build", "experiments", "time_warp")
# a private network namespace, so that netem delays only our loopback, and the workload's ROM image over the default one
SHELL = 'ip link set lo mtu 1500 up; [ -z "$ROM" ] || mount --bind "$ROM" build/ot/rom.scr.39.vmem; exec "$@"'
LINKS = {"none": {}, "2 us": dict(TW_LAT_US=2), "6 us, 1 Gbit/s": dict(TW_LAT_US=6, TW_GBPS=1),       # emulated in shared memory
         "11 us, 1 Gbit/s": dict(TW_LAT_US=11, TW_GBPS=1), "TCP + 50 us": dict(TW_NET=1)}             # TCP over loopback with netem


class Run:
    def __init__(self, method, split, to, link=None, **env):
        """method: one machine (tool), one machine, waiting or prediction. link: None for one machine."""
        self.method, self.split, self.to, self.link = method, split, to, link
        self.prog = {"one machine (tool)": "Vsplit", "prediction": "Vtw"}.get(method, "Vtw0")    # Vtw0: plain model, can only wait
        self.threads = 4 if link else 2
        if link:
            env = dict(LINKS[link], TW_MACH="0011", **env)
        if method == "prediction":
            env["TW_LOCAL"] = 1                  # predict messages from the other machine only
        self.env = {k: str(v) for k, v in env.items()}

    def once(self, workload, cycles, start):
        env = dict(os.environ, ROM=f"build/ot/wl/{workload}.scr.39.vmem" if self.split[0] == "x" else "", **self.env)
        if self.prog != "Vsplit":
            env.update(TW_FROM=str(start), TW_HASH="1", TW_WATCH="280")
            if self.env.get("TW_NET"):           # the delay is set when the measured window starts
                env["TW_NETEM"] = "tc qdisc add dev lo root netem delay 50us limit 100000"
        p = subprocess.run(["unshare", "-rnm", "sh", "-c", SHELL, "sh", os.path.join(OUT, self.split, self.prog), str(cycles), "1", "-",
                            str(self.threads), "1"], cwd=ROOT, env=env, capture_output=True, text=True)
        d, state = {}, []
        for line in p.stdout.split("\n"):
            if line.startswith('{"hash"'):
                state.append(line)
            elif line.startswith("{"):
                d.update(json.loads(line))
        if "wall_sec" not in d:
            sys.exit(f"{self.method}, {self.split}, {self.link} failed ({p.returncode}): {p.stderr[-300:]}")
        return d, hashlib.md5("\n".join(sorted(state)).encode()).hexdigest()[:8]

    def undisturbed(self, *a):
        for _ in range(3):
            u = cpu()
            r = self.once(*a)
            v = cpu()
            if ((v[0] - u[0]) - (v[2] - u[2])) / max(1, v[1] - u[1]) < 0.04:
                break
        return r


def cpu():
    """CPU time (ticks) of everything, total capacity, and CPU time of our finished runs; time in interrupts left out."""
    v = list(map(int, open("/proc/stat").readline().split()[1:9]))
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return sum(v[:3]), sum(v), (r.ru_utime + r.ru_stime) * os.sysconf("SC_CLK_TCK")


def measure(out, design, workload, size, start, reps, runs):
    """Interleaved runs; median time per cycle over cycles start..to. (The tool's runtime runs twice, and is subtracted.)"""
    us, states = [[] for _ in runs], {}
    for i in range(reps):
        for j in list(range(i % len(runs), len(runs))) + list(range(i % len(runs))):
            r = runs[j]
            d, h = r.undisturbed(workload, r.to, start)
            if r.prog == "Vsplit":
                sec = d["wall_sec"] - r.undisturbed(workload, start, start)[0]["wall_sec"]
            else:
                sec = d["steady_sec"]
                states.setdefault((r.split, r.to), set()).add(h)
            us[j].append(1e6 * sec / (r.to - start))
    for r, t in zip(runs, us):
        m = statistics.median(t)
        print(f"{design} x{size} {workload:7s} {r.method:20s} {r.split:7s} {r.link or '':16s} {m:9.2f} us/cycle {1e6 / m:10,.0f} cycles/s", flush=True)
        if out:
            with open(out, "a") as f:
                f.write(json.dumps(dict(design=design, workload=workload, size=size, method=r.method, split=r.split, link=r.link, us=round(m, 3),
                                        runs=[round(x, 3) for x in t], cycles=[start, r.to], env=r.env)) + "\n")
    print("   final states", "equal" if all(len(h) == 1 for h in states.values()) else f"DIFFER: {states}", flush=True)


def earlgrey(out, quick):
    start, reps = (2000, 1) if quick else (150000, 2)
    wait, spec = dict(HDLPDES_NBAGATE="1,1,0,0"), dict(HDLPDES_NBAGATE="1,1,1,0")     # change-gated partitions: the best choice for each method
    for workload in ("base", "crypto"):
        for size, n in ((1, 30000), (4, 15000), (16, 6000)):       # evaluations, checkpoints and rollbacks take size times as long
            to, d = start + (600 if quick else n), dict(TW_DIL=size)
            runs = [Run("one machine (tool)", "x4ap", to, **wait)] if size == 1 else []
            runs += [Run("one machine", "x4ap", to, **d, **wait), Run("one machine", "x4cp", to, TW_THR="0011", **d, **wait)]
            for link in LINKS:
                w = dict(TW_W=32)
                if link[0] == "T":                                 # the best of the windows and frame sizes tried
                    w = dict(TW_RX_US=60, **(dict(TW_W=124, TW_FLUSH=31) if size == 1 and workload == "base" else dict(TW_W=32, TW_FLUSH=4)))
                for split in ("x4ap", "x4cp"):
                    runs += [Run("waiting", split, to, link, **d, **wait), Run("prediction", split, to, link, **d, **w, **spec)]
            measure(out, "earlgrey", workload, size, start, reps, runs)


def rocket(out, quick):
    start, reps = (4000, 1) if quick else (40000, 3)
    for size, n in ((1, 200000), (8, 60000)):
        to, short = start + (n // 20 if quick else n), start + (500 if quick else 10000)
        d = dict(TW_DIL=size, HDLPDES_NBAGATE=0)                   # (change gating slows this split down)
        runs = [Run("one machine (tool)", "rocket", to, HDLPDES_NBAGATE=0)] if size == 1 else []
        runs += [Run("one machine", "rocket", to, TW_THR="0011", **d)]
        for link in LINKS:
            tcp = link[0] == "T"
            w = dict(TW_RX_US=60, TW_W=252, TW_FLUSH=8 if size > 1 else 31) if tcp else dict(TW_W=32)
            runs += [Run("waiting", "rocket", short if tcp else to, link, **d), Run("prediction", "rocket", to, link, **d, **w)]
        measure(out, "rocket", "private", size, start, reps, runs)


if __name__ == "__main__":
    which, quick = sys.argv[1], len(sys.argv) > 2
    {"earlgrey": earlgrey, "rocket": rocket}[which](None if quick else os.path.join(HERE, "data", which + ".jsonl"), quick)
