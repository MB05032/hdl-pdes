"""What saving and restoring state costs a server that works through 64 GB per simulated cycle, estimated from the measurements in data/, and
what that leaves of the gain of prediction on many servers.

Everything measured is for four threads on a computer with two channels of DDR3-1600 (i5-3450). A model far larger than the caches is limited by
the memory, so its times are scaled by the bandwidth: a server chip with twelve channels of DDR5-6000 has 22.5 times as much.

usage: estimate.py [LOGDIR [SERVERS ...]]        (LOGDIR: output of ../many_machines/run.sh, for the replays; 16 and 64 servers)"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCALE = 12 * 6000 * 8 / (2 * 1600 * 8)           # memory bandwidth: server over the computer that measured
SIZE = 64e9
L = 65, 6                                        # us one way: TCP, a lean driver or RDMA


def load(name):
    return [json.loads(x) for x in open(os.path.join(HERE, "data", name + ".jsonl"))]


share = {x["run"]: x for x in load("share")}
times = load("time")


def used(run):
    """Bytes that a copy of the design uses: machine code, state (whole pages, in 1000 cycles)."""
    x = share[run]
    return x["code_1000"], x["data_1000"]


def blocks(x):
    return x["logic"]["blocks"] + x["mem"]["blocks"]


def largest(run):
    return max((x for x in times if x["run"] == run), key=lambda x: x["copies"])


print("1. What changes in a cycle, in blocks of 32 bytes, and what is used in 1000 cycles (whole pages)\n")
print("design and program      | code MB  state MB | changed KB  share of what is used | per cycle if saved every 4, 16, 64 cycles")
for r, x in share.items():
    c, d = used(r)
    print(f"{r:23s} | {c / 1e6:7.2f}  {d / 1e6:8.2f} | {32 * blocks(x) / 1e3:10.1f}  {100 * 32 * blocks(x) / (c + d):8.2f}% | " +
          "  ".join(f"{32 * x[f'blocks_per_cycle_in_{n}'] / 1e3:5.2f}" for n in (4, 16, 64)))

print("\n2. Saving and restoring, us per copy of the design and cycle, four threads. Before: the old values are logged just before the cycle is")
print("evaluated (past the caches: written straight to memory). Second copy: the prototype's way. Alone: only the logging, state in memory.")
print("Differences below 1% are noise\n")
print("design and program      | copies   GB | a cycle | with saving: before, past the caches, second copy | saving alone  undoing a cycle | comparing everything")
for x in times:
    if x["run"] == "bw":
        continue
    f = x["fwd"]
    p = lambda v: f"{v:7.1f} ({100 * (v / f - 1):+5.1f}%)" if v else " " * 17
    print(f"{x['run']:23s} | {x['copies'] * x['threads']:5d} {x['GB']:5.2f} | {f:7.1f} | {p(x['early'])} {p(x['stream'])} {p(x['second'])} | "
          f"{x['cold']:5.2f} ({100 * x['cold'] / f:4.1f}%)  {x['undo']:5.2f} ({100 * x['undo'] / f:4.1f}%) | {x['scan']:6.1f}" + ("  WRONG" if x["wrong"] else ""))
print("\nmemory bandwidth of that computer, GB/s: " + ", ".join(f"{x['threads']} thread{'s' * (x['threads'] > 1)}: {x['read_GBps']} read, {x['copied_GBps']} copied" for x in times if x["run"] == "bw"))

print(f"\n3. A server with {SIZE / 1e9:.0f} GB in use, {SCALE:.1f} times the memory bandwidth: ms per cycle (saving: second copy | log alone)\n")
print("scaled up from          | copies | a cycle | changed MB | saving, no guess wrong | undoing a cycle | saving costs one crossing of 65 us at")
for r, s in (("piton4", "piton4"), ("c910", "c910"), ("ot_eg_base", "ot_eg_base"), ("piton4_gated", "piton4_gated"),
             ("piton4_chase192_gated", "piton4_chase192_gated"), ("ot_eg_base_gated", "ot_eg_base_gated"), ("piton4_shared_code", "piton4")):
    x, (c, d) = largest(r), used(s)
    u = d + (c if x["own_code"] else 0)
    n = SIZE / u
    k = n / x["threads"] / SCALE / 1e3           # from us per copy on its thread to ms per server
    save = x["second"] - x["fwd"], x["cold"]
    print(f"{r:23s} | {n:6.0f} | {x['fwd'] * k:7.1f} | {n * x['blocks'] * 32 / 1e6:10.0f} | {save[0] * k:10.2f} | {save[1] * k:9.2f} | {x['undo'] * k:15.2f} | " +
          " | ".join(f"{SIZE / 1e9 * L[0] / 1e3 / (v * k):5.1f} GB" for v in save))
print("waiting for the link, one or three crossings per cycle: " + ", ".join(f"{l / 1e3:.3f} or {3 * l / 1e3:.3f} ms ({l} us)" for l in L))

print("\n4. A simulator that cannot be changed: a checkpoint with fork(), pages of 4 KB\n")
for x in load("fork"):
    print(f"{x['GB']:.0f} GB, {x['threads']} thread(s): fork {x['fork_ms'] / x['GB']:.1f} ms per GB, first write to a page {x['us_per_page'] / x['threads']:.2f} us, dropping the checkpoint {x['end_ms'] / x['GB']:.1f} ms per GB")
f = [x for x in load("fork") if x["GB"] == 4 and x["threads"] == 1][0]
for r in ("piton4", "c910", "ot_eg_base"):
    x, (c, d) = share[r], used(r)
    pages = (x["logic"]["pages"] + x["mem"]["pages"]) * SIZE / (c + d)
    print(f"  {r}: {pages * 4096 / 1e9:.1f} GB in {pages / 1e6:.2f} million pages change per cycle. fork {f['fork_ms'] / f['GB'] * SIZE / 1e12:.2f} s, copying the pages {pages * f['us_per_page'] / 1e6:.2f} s on one core")

print("\n5. How much the load varies: standard deviation of the time per cycle, means over so many cycles\n")
print("                        |      1     10     50    200   1000")
for x in load("vary"):
    print(f"{x['run']:23s} | " + " ".join(f"{100 * x[f'sd_{n}']:5.1f}%" for n in (1, 10, 50, 200, 1000)))

if len(sys.argv) > 1:
    sys.path.insert(0, os.path.join(HERE, "..", "many_machines"))
    import numpy as np
    from replay import large
    from traffic import CYC, surprises
    OVER, REST, AHEAD = .03, .03, 16
    S = [surprises(os.path.join(sys.argv[1], p + ".ev"), "nothing") for p in ("matmul", "sort", "copy", "spmv", "chase48", "chase192", "shared")]
    none = np.zeros((8, CYC), bool)
    print(f"\n6. Replays of ../many_machines with these costs: saving {100 * OVER:.0f}% of the work, undoing {100 * REST:.0f}%, at most {AHEAD} cycles ahead. Speed of prediction relative to")
    print("waiting over 65 us, by the work of a server per cycle. Nothing unexpected | a wrong guess holds up the server | only the core (seven programs)")
    go = lambda s: large(s, sx, sy, w / 65, cyc=2000, spread=spread, over=OVER, rest=REST, ahead=AHEAD, look=look)
    for look, spread, W in ((1, .2, (10, 16, 25, 40, 62.5, 100, 160, 250, 400, 1000, 4000, 16000, 100000)), (1, .05, (62.5, 1000, 100000)), (4, .2, (62.5, 1000, 100000))):
        for sx, sy in ((4, 4), (8, 8)):
            if len(sys.argv) > 2 and str(sx * sy) not in sys.argv[2:]:
                continue
            print(f"\n{sx * sy} servers, their load varies by {100 * spread:.0f}%, messages are sent {look} cycle{'s' * (look > 1)} ahead")
            for w in W:
                a, b = go(none), [go(s) for s in S]
                print(f"  {w / 1e3:8.4f} ms | {a[0] / a[1]:5.2f}x | " + "  ".join(f"{x[0] / x[1]:4.2f}x" for x in b) + " | " + "  ".join(f"{x[0] / x[2]:4.2f}x" for x in b), flush=True)
    if len(sys.argv) == 2:
        print("\nThe same without a limit on running ahead, 64 servers, 100 ms, their load varies by 20%, messages are sent 1 cycle ahead")
        look, spread, w, AHEAD = 1, .2, 100000, None
        b = [go(s) for s in S]
        print("  a wrong guess holds up only the core: " + "  ".join(f"{x[0] / x[2]:4.2f}x" for x in b))
