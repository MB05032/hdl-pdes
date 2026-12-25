"""How often may a guess be wrong if one design runs on many servers? A model, nothing is measured here.

The servers form a 2D mesh and share the work evenly; one server alone needs T us per simulated cycle, and the share of each varies by 20%
between blocks of 50 cycles. L is the one-way delay of the link, k the number of times that a cycle crosses it one after the other (1: the
outputs of a partition are registers; 3: Earl Grey's split). Waiting takes the share plus up to k * L per cycle. Prediction costs 10% on top of
the share and waits only after a wrong guess, which happens with probability p per link, direction and cycle, costs c crossings (1 up to k) and
holds up the whole server. Every frame costs 0.3 us (half of that if it can travel in a batch).

usage: model.py [gains] [limits]"""
import sys

import numpy as np


def neighbours(M):
    a = next(x for x in range(round(M ** .5), 0, -1) if M % x == 0)
    b = M // a
    X, out = np.arange(M).reshape(a, b), []
    for ax, s in ((0, 1), (0, -1), (1, 1), (1, -1)):
        Y = np.full((a, b), -1)
        if ax == 0 and a > 1:
            Y[slice(0, -1) if s == 1 else slice(1, None), :] = X[slice(1, None) if s == 1 else slice(0, -1), :]
        if ax == 1 and b > 1:
            Y[:, slice(0, -1) if s == 1 else slice(1, None)] = X[:, slice(1, None) if s == 1 else slice(0, -1)]
        out.append(Y.reshape(-1))
    return np.array(out)


def run(M, T, L, k, p, c=1, over=.1, spread=.2, cyc=2000, msg=.3, seed=1):
    """Time per cycle (us): waiting, prediction."""
    r, nb = np.random.default_rng(seed), neighbours(M)
    ok = nb >= 0
    nb = np.where(ok, nb, 0)
    level = r.gamma(1 / spread ** 2, spread ** 2, (cyc // 50 + 1, M))
    W, P = np.zeros((2, M))
    for i in range(cyc):
        w = T / M * level[i // 50]
        W = np.maximum(W, np.where(ok, W[nb], -1e18).max(0) + k * L) + w + msg * ok.sum(0)
        wrong = ok & (r.random((4, M)) < p)
        P = np.maximum(P, np.where(wrong, P[nb] + c * L, -1e18).max(0)) + w * (1 + over) + msg / 2 * ok.sum(0)
    return W.max() / cyc, P.max() / cyc


def gain(M, T, L, k, p, c):
    """Speed of prediction relative to the best alternative: waiting, or one server alone."""
    w, q = run(M, T, L, k, p, c)
    return min(w, T) / q


def limit(M, T, L, k, c, G):
    """The largest p with a gain of G, or None."""
    if gain(M, T, L, k, 0., c) < G:
        return None
    if gain(M, T, L, k, 1., c) >= G:
        return 1.
    a, b = 0., 1.
    for _ in range(9):
        m = (a * b) ** .5 if a > 0 else b / 8
        if gain(M, T, L, k, m, c) >= G:
            a = m
        else:
            b = m
    return a


if __name__ == "__main__":
    what = sys.argv[1:] or ["gains", "limits"]
    if "gains" in what:
        print("Gain by the share p of wrong guesses, T = 1000 us")
        P = (.0, .02, .2, .5, 1.)
        for L in (65., 6.):
            for k, c in ((3, 1), (3, 3), (1, 1)):
                print(f"  L = {L:.0f} us, {k} crossings per cycle, a wrong guess costs {c}:  p = " + "  ".join(f"{100 * p:3.0f}% " for p in P))
                for M in (4, 16, 64):
                    print(f"    {M:2d} servers" + " " * 45 + "  ".join(f"{gain(M, 1000., L, k, p, c):4.2f}x" for p in P), flush=True)
    if "limits" in what:
        print("Largest p for a gain, T = 1000 us, L = 65 us")
        for k, c in ((3, 3), (3, 1), (1, 1)):
            print(f"  {k} crossings per cycle, a wrong guess costs {c}:      3x      2x    1.5x    1.2x      1x")
            for M in (8, 16, 32, 64):
                x = [limit(M, 1000., 65., k, c, G) for G in (3, 2, 1.5, 1.2, 1)]
                print(f"    {M:2d} servers" + " " * 32 + " ".join("   none" if v is None else f"{100 * v:6.1f}%" for v in x), flush=True)
