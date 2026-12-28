"""The memory of OpenPiton 2x2 (1 MB at 0x80000000) for one of the programs.

usage: image.py CODE KIND OUT     CODE: the program as raw bytes; or the design's program.hex, with KIND hex
Every core has 224 KB from 0x80010000 on, filled with random bytes; chaseN and spmv need other contents."""
import random
import struct
import sys

code, kind, out = sys.argv[1:]
if kind == "hex":                                # lines of eight 64-bit words, the last word first, the first byte of a word on top
    b = b"".join((int(line, 16) >> 64 * k & (1 << 64) - 1).to_bytes(8, "big") for line in open(code) for k in range(8))
else:
    b = bytearray(open(code, "rb").read())
    assert len(b) < 0x10000, "the program is too long"
    r = random.Random(1)
    b = b.ljust(0x10000, b"\0") + r.randbytes(0x100000 - 0x10000)
    for h in range(4):
        base = 0x10000 + h * 0x38000
        if kind.startswith("chase"):             # one chain through all lines of N KB
            n = int(kind[5:]) * 16
            p = list(range(1, n))
            r.shuffle(p)
            p = [0] + p
            for i in range(n):
                struct.pack_into("<Q", b, base + 64 * p[i], p[(i + 1) % n])
        if kind == "spmv":                       # values, column numbers and, in the first core's memory, the vector
            for i in range(8192):
                struct.pack_into("<d", b, base + 8 * i, 1.0 + (i & 7))
                struct.pack_into("<I", b, base + 8 * 9216 + 4 * i, r.randrange(4096))
            if h == 0:
                for i in range(4096):
                    struct.pack_into("<d", b, base + 0x28000 + 8 * i, 1.0 + (i % 5))
assert len(b) == 1 << 20
open(out, "wb").write(b)
