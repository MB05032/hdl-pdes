"""What crosses the links between the cores of OpenPiton 2x2, from the logs that probe.cpp writes, and how often it surprises a guess:
  nothing  the guess is that nothing comes. Data and flow-control credits are surprises.
  credits  the credit for a piece of data is expected a fixed time after it was sent. Data and credits off that time are surprises.
  data     only data are surprises: the limit of the second guess, with every credit guessed right.

usage: traffic.py LOGDIR [PROGRAM ...]: a table of the rates"""
import os
import sys

import numpy as np

EV = np.dtype([("cyc", "<u4"), ("link", "u1"), ("valid", "u1"), ("cred", "u1"), ("pad", "u1"), ("h", "<u8")])
LINKS = [(0, 1), (1, 0), (0, 2), (2, 0), (1, 3), (3, 1), (2, 3), (3, 2)]     # (link 2k + 1 is the way back of link 2k)
BACK = [i ^ 1 for i in range(8)]
GUESSES = ("nothing", "credits", "data")
CYC = 100000                                                                 # cycles in a log
PROGRAMS = ("cached", "dhry", "matmul", "sort", "copy", "spmv", "chase48", "chase192", "shared")


def events(path):
    return np.fromfile(path, EV)


def crossings(path):
    """Data and credits, each as bits by link, network and cycle."""
    t = events(path)
    t = t[t["link"] < 8]
    data, cred = np.zeros((2, 8, 3, CYC), bool)
    for n in range(3):
        for a, f in ((data, "valid"), (cred, "cred")):
            x = t[t[f] >> n & 1 > 0]
            a[x["link"], n, x["cyc"]] = True
    return data, cred


def delay(data, cred, most=24):
    """The most common number of cycles between data and its credit on the way back, and the share of the data that it holds for."""
    f = data[BACK]
    n = f[:, :, :-most].sum()
    if not n:
        return 1, 1.0
    s = [(f[:, :, :-most] & cred[:, :, k:CYC - most + k]).sum() / n for k in range(1, most + 1)]
    return 1 + int(np.argmax(s)), float(max(s))


def surprises(path, guess):
    """Bits by link and cycle."""
    data, cred = crossings(path)
    s = data.any(1)
    if guess == "nothing":
        s |= cred.any(1)
    elif guess == "credits":
        k, _ = delay(data, cred)
        exp = np.zeros_like(cred)
        exp[:, :, k:] = data[BACK][:, :, :-k]
        s |= (exp != cred).any(1)
    return s


def requests(path):
    """Requests per core and 1000 cycles, all and those for another tile's part of the L2 cache: headers on the first network."""
    e = events(path)
    n = far = 0
    for core in range(4):
        q = e[e["link"] == 16 + 4 * core]["h"]
        j = 0
        while j < len(q):
            h = int(q[j])
            n += 1
            far += (h >> 42 & 255, h >> 34 & 255) != (core & 1, core >> 1)
            j += 1 + (h >> 22 & 255)             # (the header says how many words follow)
    return n / 4 / CYC * 1000, far / 4 / CYC * 1000


if __name__ == "__main__":
    print(f"{'':9s} | requests per core and | a link between two cores surprises, | a core is surprised, share  | credit after\n"
          f"{'program':9s} | 1000 cycles (far)     | share of cycles: {' '.join(f'{g:7s}' for g in GUESSES)}| of cycles: same three       | n cycles: share")
    for p in sys.argv[2:] or PROGRAMS:
        f = os.path.join(sys.argv[1], p + ".ev")
        s = [surprises(f, g) for g in GUESSES]
        core = [np.mean([x[[i for i, (_, b) in enumerate(LINKS) if b == c]].any(0).mean() for c in range(4)]) for x in s]
        n, far = requests(f)
        k, share = delay(*crossings(f))
        print(f"{p:9s} | {n:5.1f} ({far:4.1f})          | " + " " * 17 + " ".join(f"{100 * x.mean():6.1f}%" for x in s) + " |      " +
              " ".join(f"{100 * x:6.1f}%" for x in core) + "| " + (f"{k}: {100 * share:.0f}%" if n else "-"))
