"""The tables of docs/OPTIMISM.md, from data/*.jsonl: tables.py

"Best" is the faster of the splits measured. Speeds are relative to the best program on one machine with two cores, and the
value of prediction is the time of the best alternative (that program, or two machines that wait) over its own time."""
import collections
import json
import os

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
LINKS = {"2 us": "2 µs", "6 us, 1 Gbit/s": "6 µs, 1 Gbit/s", "11 us, 1 Gbit/s": "11 µs, 1 Gbit/s", "TCP + 50 us": "TCP + 50 µs"}
DELAY = {"2 us": 2, "6 us, 1 Gbit/s": 6, "11 us, 1 Gbit/s": 11, "TCP + 50 us": 65}      # one way, µs; TCP itself takes about 15 µs


def load(name):
    with open(os.path.join(DATA, name + ".jsonl")) as f:
        return [json.loads(line) for line in f]


def table(head, rows):
    print("| " + " | ".join(head) + " |\n|" + "---|" * len(head))
    for r in rows:
        print("| " + " | ".join(r) + " |")
    print()


class Best:
    """The fastest run per method and link for one design, workload and size (runs of the two-machine comparison only)."""
    def __init__(self, records, workload, size):
        t = collections.defaultdict(list)
        for r in records:
            if r["workload"] == workload and r["size"] == size and "cores" not in r:
                t[r["method"].replace(" (tool)", ""), r["link"]].append((r["us"], r["split"]))
        self.t = {k: min(v) for k, v in t.items()}
        self.one = self.t["one machine", None][0]

    def us(self, method, link):
        return self.t[method, link][0]

    def speed(self, method, link):
        return self.one / self.us(method, link)

    def value(self, link):
        w = self.us("waiting", link)
        return (w if link == "none" else min(w, self.one)) / self.us("prediction", link)

    def points(self):
        """(time per cycle on one machine / one-way delay, value of prediction) for every link measured"""
        return [(self.one / d, self.value(k)) for k, d in DELAY.items() if ("waiting", k) in self.t]

    def cells(self, link):
        f = lambda m: f"{self.us(m, link):.{0 if self.one > 100 else 1}f} ({self.speed(m, link):.2f}×)"
        return [f("waiting"), f("prediction"), f"{self.value(link):.2f}×"]


def main():
    eg, rk = load("earlgrey"), load("rocket")
    b = {(w, s): Best(eg, w, s) for w in ("base", "crypto") for s in (1, 4, 16)}
    r = {s: Best(rk, "private", s) for s in (1, 8, 64)}
    print("Value of prediction by (time per cycle on one machine) / (one-way delay)\n")
    pts = [[p for s in (1, 4, 16) for p in b[w, s].points()] for w in ("base", "crypto")] + [[p for x in r.values() for p in x.points()]]
    rows = []
    for lo, hi, name in ((0, 1, "below 1"), (1, 10, "1 to 10"), (10, 30, "10 to 30"), (30, 1e9, "above 30")):
        v = [sorted(f"{y:.2f}" for x, y in q if lo <= x < hi) for q in pts]
        rows.append([name] + ["–".join(dict.fromkeys((x[0], x[-1]))) + "×" for x in v])
    table(["ratio", "Earl Grey `base`", "Earl Grey `crypto`", "Rocket"], rows)
    for s in (1, 4, 16):
        print(f"Earl Grey, size {s}: µs per cycle (speed relative to one machine: base {b['base', s].one:.1f} µs, crypto {b['crypto', s].one:.1f} µs)\n")
        table(["link", "`base`: waiting", "prediction", "value", "`crypto`: waiting", "prediction", "value"],
              [[n] + b["base", s].cells(k) + b["crypto", s].cells(k) for k, n in dict(none="none", **LINKS).items()])
    print("What each step adds: speed relative to one machine at 1 / 4 / 16 times Earl Grey's size\n")
    f = lambda w, m, k: " / ".join(f"{b[w, s].speed(m, k):.2f}" for s in (1, 4, 16))
    table(["", "`base`", "`crypto`"], [[n, f("base", m, k), f("crypto", m, k)] for n, m, k in (
        ("TCP, waiting", "waiting", "TCP + 50 us"), ("TCP, prediction", "prediction", "TCP + 50 us"),
        ("11 µs link, waiting", "waiting", "11 us, 1 Gbit/s"), ("11 µs link, prediction", "prediction", "11 us, 1 Gbit/s"),
        ("6 µs link, waiting", "waiting", "6 us, 1 Gbit/s"), ("6 µs link, prediction", "prediction", "6 us, 1 Gbit/s"))])

    print("Earl Grey, all workloads, cycles 150k-300k, over TCP: thousand cycles/s\n")
    c = {(x["workload"], x["method"], x["cores"], x["link"]): 1e3 / x["us"] for x in eg if "cores" in x}
    rows = []
    for w in ("base", "cpu", "crypto", "periph", "idle"):
        one = c[w, "one machine (tool)", "2", None]
        rows.append([f"`{w}`", f"{one:.1f}"] + [f"{y:.1f} ({y / one:.2f}×)" for y in (c[w, "prediction", "2x2", f"TCP + {d} us"] for d in (50, 270))]
                    + [f"{c[w, 'one machine (tool)', '4', None]:.1f}"])
    table(["workload", "one machine, 2 cores", "two machines, prediction, 50 µs", "270 µs", "one machine, 4 cores"], rows)

    print("Rocket (private data), µs per cycle\n")
    rows = [[f"{s}×", f"{x.one:.1f}", LINKS[k]] + x.cells(k) for s, x in r.items() for k in LINKS if ("waiting", k) in x.t]
    table(["size", "one machine", "link", "waiting", "prediction", "value"], rows)

    print("Four dies, one per machine, cycles/s\n")
    d = {(r["link"], r["method"]): 1e6 / r["us"] for r in load("dies")}
    ms = ["no lookahead", "lookahead 4", "lookahead 16", "predicted"]
    table(["added delay"] + ms, [[k.replace("TCP + ", "").replace("us", "µs")] + [f"{d[k, m]:,.0f}" for m in ms] for k in dict.fromkeys(k for k, _ in d)])

    rp = {}
    for r in load("replays"):
        k = r["design"], r["machines"], r["cores"], r["link_us"], r["core_latency"], r["prediction"]
        rp[k] = min(r["us"], rp.get(k, 1e9))
    designs = list(dict.fromkeys(k[0] for k in rp))
    print("Replays: gain of perfect prediction inside one machine, by number of cores\n")
    g = lambda d, c: rp.get((d, 1, c, None, None, None), 0) / rp.get((d, 1, c, None, None, "all messages"), 1e9)
    table(["design"] + [str(c) for c in (2, 4, 8, 16)], [[d] + [f"{g(d, c):.2f}" for c in (2, 4, 8, 16)] for d in designs])
    print("Replays: value of perfect prediction between two machines (upper bound)\n")
    rows = []
    for d in designs:
        for c in (2, 4, 8):
            one = min((rp[d, 1, k, None, None, None] for k in (2, 4, 8) if k <= c and (d, 1, k, None, None, None) in rp), default=0)
            p = [v for k, v in rp.items() if k[:3] == (d, 2, 2 * c) and k[5] == "between machines"]
            if one and p:
                w = [rp.get((d, 2, 2 * c, u, None, None)) for u in (2, 6, 11, 50)]
                rows.append([d, f"2 × {c}", f"{one:.2f}", f"{min(p):.2f}"] + [f"{min(one, x) / min(p):.2f}" if x else "–" for x in w])
    table(["design", "cores", "one machine", "prediction", "2 µs", "6 µs", "11 µs", "50 µs"], rows)


if __name__ == "__main__":
    main()
