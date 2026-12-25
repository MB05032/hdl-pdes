"""Netlists from and to Yosys in little memory: load() reads the JSON that write_json made, dump() writes such a dictionary
as RTLIL, Yosys' own text format.

Yosys' JSON reader makes an object of some 160 bytes for every bit of every connection: 11 GB for the 72 million of four
OpenPiton tiles cut into units. Python's makes an integer of 32 bytes for each of them.

Yosys' RTLIL reader starts a token over whenever it has read another 8 KB of it: the contents of a memory of one megabyte
take 25 seconds. So dump() writes a name instead. The steps that only move cells need not see the contents, load() puts them
back. For the others contents() has them as commands of a script, which Yosys reads line by line.
(Only for those: of all other parameters Yosys checks the width. The priorities of 500 write ports are 250,000 bits.)
"""
import array
import json
import sys

_MEM = ("$mem", "$mem_v2")
_ESC = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t"}
LONG = 1 << 16                               # digits of long memory contents
_names, _long = {}, {}                       # their names, the contents of these names


def load(path):
    "A JSON file in which equal numbers are one object."
    class Ints(dict):
        def __missing__(self, s):
            v = self[s] = int(s)
            return v
    with open(path) as f:
        F = json.load(f, parse_int=Ints().__getitem__)
    if _long:
        for m in F["modules"].values():
            for c in m["cells"].values():
                if c["type"] in _MEM and c["parameters"]["INIT"] in _long:
                    c["parameters"]["INIT"] = _long[c["parameters"]["INIT"]]
    return F


def _id(s):
    return s if s[0] in "\\$" else "\\" + s


def _const(v):
    "The value of a parameter or attribute, as read_json understands it: a string of binary digits is a number."
    if isinstance(v, int):
        return str(v)
    if not v.strip("01xz"):
        return f"{len(v)}'{v}"
    if not v.rstrip(" ").strip("01xz"):          # (a space at the end marks a string that looks like a number)
        v = v[:-1]
    if v.isascii() and v.isprintable() and '"' not in v and "\\" not in v:
        return f'"{v}"'
    return '"' + "".join(_ESC.get(c, c if " " <= c < "\x7f" else "".join(f"\\{b:03o}" for b in c.encode())) for c in v) + '"'


def _name(v):
    "The name of long memory contents."
    n = _names.setdefault(v, f"long_constant_{len(_names)}")
    _long[n] = v
    return f'"{n}"'


def contents(F):
    "Commands that give the memories of F, written by dump(), their long contents, and make sure that none is left without."
    v = dict.fromkeys(c["parameters"]["INIT"] for m in F["modules"].values() for c in m["cells"].values() if c["type"] in _MEM)
    v = [x for x in v if len(x) > LONG]
    return [f"setparam -set INIT {len(x)}'b{x} r:INIT={_names[x]}" for x in v] + ["select -assert-none r:INIT=long_constant_*"] * bool(v)


def dump(F, path, first=None):
    """Writes the design F, without the source lines. What read_rtlil makes of the file is what read_json would make of the JSON,
    created in the same order (Yosys goes through its dictionaries backwards) and with the same names for nets that have none.
    Long memory contents are names, for load() in this process and contents(). Returns {module: number of its first net without
    a name}; first: what this was for all modules, if F is a part of them."""
    auto, n = 0, dict(first or {})
    with open(path, "w") as f:
        for mn, m in reversed(F["modules"].items()):
            if m.get("memories") or m.get("processes"):
                sys.exit(f"module {mn} has memories or processes: they have to be cells")
            n[mn] = auto = n.get(mn, auto)
            auto = _module(f, mn, m, auto)
        n[""] = max(n.get("", 0), auto)
        f.write(f"autoidx {n[''] + 1}\n")
    return n


def _module(f, mn, m, auto):
    ports, nets, cells = m.get("ports", {}), m.get("netnames", {}), m["cells"]
    lists = [v["bits"] for g in (ports, nets) for v in g.values()] + [v for c in cells.values() for v in c["connections"].values()]
    # where a net bit is found: number of the wire that stands for it (from 1) << 32 | position there
    at = array.array("q", [0]) * (2 + max((x for v in lists for x in v if isinstance(x, int)), default=0))
    del lists
    wires, con, L, C = [None], [], [], []

    def part(p, n):
        "n bits of a wire, from the one at p on"
        nm, w = wires[p >> 32]
        i = p & 0xffffffff
        return nm if n == w else f"{nm} [{i}]" if n == 1 else f"{nm} [{i + n - 1}:{i}]"

    def signal(bits):
        "A list of bits: parts of wires and constants, the highest first."
        nonlocal auto
        try:
            v = [at[x] for x in bits]
        except TypeError:                        # (constants among them)
            v = [at[x] if isinstance(x, int) else x for x in bits]
        if 0 in v:                               # nets without a name
            for x in bits:
                if isinstance(x, int) and not at[x]:
                    auto += 1
                    while f"$auto$jsonparse.cc:552:json_import${auto}" in nets:
                        auto += 1
                    at[x] = len(wires) << 32
                    wires.append((f"$auto$jsonparse.cc:552:json_import${auto}", 1))
                    L.append(f"  wire {wires[-1][0]}\n")
            v = [at[x] if isinstance(x, int) else x for x in bits]
        out, i, n = [], 0, len(v)
        while i < n:
            p, j = v[i], i + 1
            if isinstance(p, int):
                while j < n and v[j] == p + j - i:
                    j += 1
                out.append(part(p, j - i))
            else:
                while j < n and isinstance(v[j], str):
                    j += 1
                out.append(f"{j - i}'{''.join(reversed(v[i:j]))}")
            i = j
        return out[0] if len(out) == 1 else "{ " + " ".join(reversed(out)) + " }"

    def attributes(o, S, pre="  "):
        S.extend(f"{pre}attribute {_id(k)} {_const(v)}\n" for k, v in reversed(o.get("attributes", {}).items()) if k != "src")

    def wire(nm, v, more=""):
        attributes(nets.get(nm, {}), L)
        L.append(f"  wire width {len(v['bits'])}" + (f" offset {v['offset']}" if v.get("offset") else "") + (" upto" if v.get("upto") else "") +
                 f"{more} {_id(nm)}\n")
        wires.append((_id(nm), len(v["bits"])))
        return len(wires) - 1

    def name(w, bits, inp=False):
        "Wire w stands for those of its bits that have no wire yet, and is connected with the wires of the others."
        i, n = 0, len(bits)
        while i < n:
            x, p, j = bits[i], w << 32 | i, i + 1
            if isinstance(x, str):
                while j < n and isinstance(bits[j], str):
                    j += 1
                con.append((p, "".join(reversed(bits[i:j])), j - i))
            elif not at[x]:
                at[x] = p
            elif at[x] != p and inp:             # (two input ports on one net: the last one counts)
                con.append((at[x], p, 1))
                at[x] = p
            elif at[x] != p:
                q = at[x]
                while j < n and isinstance(bits[j], int) and at[bits[j]] == q + j - i:
                    j += 1
                con.append((p, q, j - i))
            i = j

    number = {}
    for k, (nm, v) in enumerate(ports.items()):
        number[nm] = wire(nm, v, (" signed" if v.get("signed") else "") + f" {v['direction']} {k + 1}")
        name(number[nm], v["bits"], v["direction"] == "input")
    for nm, v in reversed(nets.items()):
        name(number[nm] if nm in number else wire(nm, v), v["bits"])
    for cn, c in reversed(cells.items()):
        attributes(c, C)
        C.append(f"  cell {_id(c['type'])} {_id(cn)}\n")
        C.extend(f"    parameter {_id(k)} {_name(v) if k == 'INIT' and c['type'] in _MEM and len(v) > LONG else _const(v)}\n"
                 for k, v in reversed(c.get("parameters", {}).items()))
        C.extend(f"    connect {_id(k)} {signal(v)}\n" for k, v in reversed(c["connections"].items()))
        C.append("  end\n")
    M = []
    attributes(m, M, "")
    f.writelines(M + [f"module {_id(mn)}\n"])
    f.writelines(L)
    f.writelines(C)
    f.writelines(f"  connect {part(p, n)} " + (f"{n}'{q}" if isinstance(q, str) else part(q, n)) + "\n" for p, q, n in reversed(dict.fromkeys(con)))
    f.write("end\n")
    return auto
