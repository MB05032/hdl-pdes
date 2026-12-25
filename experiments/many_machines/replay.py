"""What the surprises cost: replays of the traffic that probe.cpp logged. Times are in units of the link's one-way delay.

A core that gets something it did not guess is only sure of that cycle one delay after the sender was. Until then its work is thrown away.
r: work of a server per simulated cycle; every simulated core has a host core, so r is also what a cycle takes one core. Predicting costs 10%
on top. Waiting takes r + 1 per cycle, because the network's outputs cross the link once per cycle.

  2x2 cores, one per server: the logged order of events
  many servers with 8 x 4 cores each, on one mesh: every link between two cores carries a logged link's traffic, shifted in time at random
  (both directions together, because credits answer data). What a surprise holds up:
    server  the whole server, because its partitions wait for each other (the prototype's best setting)
    core    only the core it reaches; cores of the same server surprise each other as well, without the delay

usage: replay.py LOGDIR [PROGRAM ...]"""
import os
import sys

import numpy as np

from traffic import CYC, GUESSES, LINKS, surprises

OVER, SPREAD = 0.1, 0.2                          # cost of predicting; how much a server's work varies between blocks of 50 cycles
T = 1000                                         # one server alone needs this many us per cycle (a guess for a server chip)


def small(s, r):
    """Speed of prediction relative to waiting for four servers with a core each."""
    t, a = [0.0] * 4, r * (1 + OVER)
    for row in s.T.tolist():
        q = t[:]
        for i, on in enumerate(row):
            if on and t[LINKS[i][0]] + 1 > q[LINKS[i][1]]:
                q[LINKS[i][1]] = t[LINKS[i][0]] + 1
        t = [x + a for x in q]
    return (r + 1) * CYC / max(t)


def large(s, sx, sy, r, tx=8, ty=4, cyc=4000, seed=1, spread=SPREAD):
    """sx x sy servers with tx x ty cores. Time per cycle: waiting, prediction if a surprise holds up the server, only the core."""
    g = np.random.default_rng(seed)
    X, Y, S = sx * tx, sy * ty, sx * sy
    n = X * Y
    xy = np.stack(np.meshgrid(np.arange(X), np.arange(Y)), -1).reshape(-1, 2)
    src, dst, far = [], [], []
    for d in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        q = xy + d
        ok = (q >= 0).all(1) & (q < (X, Y)).all(1)
        a, b = q[ok], xy[ok]
        src.append(a[:, 1] * X + a[:, 0])
        dst.append(b[:, 1] * X + b[:, 0])
        far.append((a // (tx, ty) != b // (tx, ty)).any(1))
    src, dst, far = map(np.concatenate, (src, dst, far))
    server = xy[:, 1] // ty * sx + xy[:, 0] // tx
    _, pair = np.unique(np.minimum(src, dst) * n + np.maximum(src, dst), return_inverse=True)
    m = pair.max() + 1
    link = 2 * g.integers(0, 4, m)[pair] + (g.integers(0, 2, m)[pair] ^ (src > dst))
    shift = g.integers(0, CYC, m)[pair]
    level = g.gamma(1 / spread ** 2, spread ** 2, (cyc // 50 + 1, S)) if spread else np.ones((cyc // 50 + 1, S))
    fs, fd = server[src[far]], server[dst[far]]
    A, B, W = np.zeros(S), np.zeros(n), np.zeros(S)
    for c in range(cyc):
        on, w = s[link, (c + shift) % CYC], r * level[c // 50]
        q, e = A.copy(), on[far]
        np.maximum.at(q, fd[e], A[fs[e]] + 1)
        A = q + w * (1 + OVER)
        q = B.copy()
        np.maximum.at(q, dst[on], B[src[on]] + far[on])
        B = q + w[server] * (1 + OVER)
        q = W.copy()
        np.maximum.at(q, fd, W[fs] + 1)
        W = q + w
    return W.max() / cyc, A.max() / cyc, B.max() / cyc


def ratio(x):
    return x[0] / x[2]


if __name__ == "__main__":
    names = sys.argv[2:]
    S = {p: [surprises(os.path.join(sys.argv[1], p + ".ev"), g) for g in GUESSES] for p in names}
    print("Speed of prediction relative to waiting, by guess: " + ", ".join(GUESSES))
    print("four servers with a core each, the logged order (in brackets: shifted at random, to check the larger cases)")
    for r in (1.0, 0.25):
        for p in names:
            print(f"  r = {r:4.2f} {p:9s} " + "  ".join(f"{small(s, r):4.2f}x ({ratio(large(s, 2, 2, r, 1, 1, 20000, spread=0)):4.2f}x)" for s in S[p]), flush=True)
    none = np.zeros((8, CYC), bool)
    for L in (65, 6):
        for sx, sy in ((2, 2), (4, 4), (8, 8)):
            r = T / L / (sx * sy)
            wait, _, best = large(none, sx, sy, r)
            print(f"{sx * sy} servers with 32 cores each, L = {L} us: waiting needs {wait * L:.0f} us per cycle; without surprises {wait / best:4.2f}x; a surprise holds up the server | only a core")
            for p in names:
                x = [large(s, sx, sy, r) for s in S[p]]
                print(f"  {p:9s} " + "  ".join(f"{w / a:4.2f}x" for w, a, _ in x) + "  |  " + "  ".join(f"{w / b:4.2f}x" for w, _, b in x), flush=True)
