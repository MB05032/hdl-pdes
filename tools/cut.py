"""Cuts a flat netlist (the dictionary that Yosys' write_json writes, see rtlil.py) into one module per partition.

tools/gsplit.py did this with Yosys' submod until it met OpenPiton: ten minutes for every try. submod also makes ports of
whole wires. A bus of which each of eight cores drives a part, or reads one, became eight times the bus, and each core
waited for the seven others.
"""
import array
import re

# cells that stay without a reader, and registers and memories (for the choice of a net's name)
SIDE = {"$assert", "$assume", "$live", "$fair", "$cover", "$overwrite_tag", "$print", "$check", "$scopeinfo"}
REG = {"$sr", "$ff", "$dff", "$dffe", "$dffsr", "$dffsre", "$adff", "$adffe", "$aldff", "$aldffe", "$sdff", "$sdffe", "$sdffce",
       "$dlatch", "$adlatch", "$dlatchsr", "$memrd", "$memrd_v2", "$mem", "$mem_v2", "$fsm", "$anyinit"}
MANY = -1


class Shared(Exception):
    """Nets with drivers in more than one partition (a bus with three-state drivers). groups: names of partitions that share one."""

    def __init__(self, text, groups):
        super().__init__(text)
        self.groups = groups


def _id(s):
    return s if s[0] in "\\$" else "\\" + s


def _keep(o):
    return "1" in str(o.get("attributes", {}).get("keep", "0"))


def keeps(M, t, memo):
    "Whether Yosys keeps instances of the module t that nobody reads: there is something in it that has to stay."
    if t not in memo:
        memo[t] = True
        memo[t] = _keep(M[t]) or any(stays(M, c, memo) for c in M[t]["cells"].values()) or any(map(_keep, M[t]["netnames"].values()))
    return memo[t]


def stays(M, c, memo):
    return c["type"] in SIDE or _keep(c) or c["type"] in M and keeps(M, c["type"], memo)


def _nets(v):
    return [x for x in v if x.__class__ is int]


def _of(get, v):
    "The values of get for the nets among some bits (the others are constants)."
    try:
        return set(map(get, v))
    except TypeError:
        return {get(x) for x in v if x.__class__ is int}


def slice_of(nm, w, lo, n):
    "The name of the n bits from the one at position lo on of the wire nm, whose entry in netnames is w ($: none)."
    if n == len(w.get("bits", "1")):
        return nm
    if w.get("upto"):
        return "$"
    m = re.fullmatch(r"(.+)\[(\d+):(\d+)\]", nm)
    lo += int(m[3]) if m else w.get("offset", 0)
    return f"{m[1] if m else nm}[{lo + n - 1}:{lo}]"


def unread(mods, t, memo):
    "Input bits of the module t that nothing in it reads: {port: {position}}."
    got = used(mods, t, None, memo)[0]
    return {p: s for p, q in mods[t]["ports"].items() if q["direction"] == "input" for s in [{i for i in range(len(q["bits"])) if (p, i) not in got}] if s}


def used(mods, t, want, memo):
    """What is read in the module t if its outputs `want`, {(port, position)}, are (None: all of them): (the input bits, {(port, position)}; the cells, None
    for all of them; {instance: its `want`}). What a cell reads does not count if nobody reads the cell, over any number of others. Yosys has
    removed such cells, but it does not see what is left unread of a module that stays one in t: a bus goes through a queue, and behind it
    somebody needs a part of it."""
    if (t, want) in memo:
        return memo[t, want]
    m, pdir = mods[t], {}
    cells, ports = m["cells"], m["ports"]

    def dirs(c):
        k = c["type"]
        if k not in mods:
            return c.get("port_directions", {})
        if k not in pdir:
            pdir[k] = {p: q["direction"] for p, q in mods[k]["ports"].items()}
        return pdir[k]
    outs = [x for p, q in ports.items() if q["direction"] != "input" for i, x in enumerate(q["bits"]) if want is None or (p, i) in want]
    live, asks = None, {}
    if any(m.get("attributes", {}).get(x) for x in ("blackbox", "whitebox")):
        got = lambda x: True  # noqa: E731
    elif want is None and not any(c["type"] in mods for c in cells.values()):
        rd = set(outs)
        for c in cells.values():
            d = dirs(c)
            for p, v in c["connections"].items():
                if d.get(p) != "output":
                    rd.update(v)
        got = rd.__contains__
    else:
        n = 1 + max([x for g in (ports, m["netnames"]) for q in g.values() for x in _nets(q["bits"])] +
                    [x for c in cells.values() for v in c["connections"].values() for x in _nets(v)], default=0)
        drv, seen, live, todo, subs, kept = [()] * n, bytearray(n), set(), [], set(), {}         # (drv: net -> the cells that drive it)
        for cn, c in cells.items():
            d, me = dirs(c), (cn,)
            for p, v in c["connections"].items():
                if d.get(p) != "input":
                    for x in _nets(v):
                        drv[x] = drv[x] + me if drv[x] and cn not in drv[x] else drv[x] or me

        def need(v):
            for x in v:
                if x.__class__ is int and not seen[x]:
                    seen[x] = 1
                    for cn in drv[x]:
                        if cells[cn]["type"] in mods:
                            subs.add(cn)
                        elif cn not in live:
                            live.add(cn)
                            todo.append(cn)
        need(outs)
        for w in m["netnames"].values():
            if _keep(w):
                need(w["bits"])
        for cn, c in cells.items():
            if c["type"] in mods and stays(mods, c, kept):
                subs.add(cn)
            elif stays(mods, c, kept):
                live.add(cn)
                todo.append(cn)
        while todo or subs:
            cn = todo.pop() if todo else subs.pop()
            c, d, v = cells[cn], dirs(cells[cn]), cells[cn]["connections"]
            if c["type"] in mods:
                ask = frozenset((p, i) for p, y in v.items() if d.get(p) != "input" for i, x in enumerate(y) if x.__class__ is int and seen[x])
                if _keep(c) or len(ask) == sum(len(q["bits"]) for p, q in mods[c["type"]]["ports"].items() if d[p] != "input"):
                    ask = None
                asks[cn] = ask
                need([v[p][i] for p, i in used(mods, c["type"], ask, memo)[0] if i < len(v.get(p, ()))])
            else:
                for p, y in v.items():
                    if d.get(p) != "output":
                        need(y)
        got = lambda x: x.__class__ is int and seen[x]  # noqa: E731
    memo[t, want] = {(p, i) for p, q in ports.items() if q["direction"] == "input" for i, x in enumerate(q["bits"]) if got(x)}, live, asks
    return memo[t, want]


def idle(mods, mod, root=""):
    """A function of (instance, cell in its module): is that a cell inside of the instance `root` whose result never gets to an output of `root`?
    mod: {path of an instance: its module}."""
    memo, at = {}, {root: (mod[root], None)}

    def want(P):
        if P not in at:
            i = P.rfind(".")
            while i >= 0 and not (P[:i] in mod and P[i + 1:] in mods[mod[P[:i]]]["cells"]):      # (names can have dots)
                i = P.rfind(".", 0, i)
            at[P] = mod[P], used(mods, *want(P[:max(i, 0)]), memo)[2].get(P[i + 1:], frozenset())
        return at[P]

    def dead(P, cell):
        live = used(mods, *want(P), memo)[1]
        return live is not None and cell not in live
    return dead


def cut(F, top, single=frozenset(), split=None):
    """The design F (it is used up) with the cells of the module top moved to modules <top>_<name>, one for every name in
    their attribute submod, and without cells that nobody reads.

    A partition has an output port for each port of a cell that drives a net which others read, and an input port for each
    wire that others drive: of the names of a net, that of the wire which Yosys' opt_clean would let stand for it. Ports
    and wires go from the first to the last bit that the partition uses. They are in the order in which its cells
    use them, so that the copies of a block come out equal. single: nets that get a port of their own. split: {"cell|port":
    [[position]]}, bits of an output port that become ports of their own, also where they are read."""
    M, T = F["modules"], F["modules"][top]
    used, todo = {top}, [top]                    # modules that have an instance
    while todo:
        new = {c["type"] for c in M[todo.pop()]["cells"].values() if c["type"] in M} - used
        used |= new
        todo += new
    M = {mn: m for mn, m in M.items() if mn in used}
    F.clear()
    cells, ports = T["cells"], T["ports"]
    nets = {nm: v for nm, v in T["netnames"].items() if nm not in ports}
    pdir = {t: {p: q["direction"] for p, q in m["ports"].items()} for t, m in M.items()}

    def dirs(c):
        return pdir.get(c["type"]) or c.get("port_directions", {})

    # buffers are names
    to = {}
    for cn in [cn for cn, c in cells.items() if c["type"] in ("$pos", "$buf", "$_BUF_") and not _keep(c)]:
        c = cells.pop(cn)
        a, y = c["connections"]["A"], c["connections"]["Y"]
        a = a + [a[-1] if a and c["type"] == "$pos" and "1" in c["parameters"]["A_SIGNED"] else "0"] * (len(y) - len(a))
        to.update((q, x) for q, x in zip(y, a) if q != x and q.__class__ is int)
    if to:
        def end(x):
            while x in to:
                x = to[x]
            return x
        to = {x: end(x) for x in to}
        ports, nets = ({nm: {**v, "bits": [to.get(x, x) for x in v["bits"]]} for nm, v in g.items()} for g in (ports, nets))
        cells = {cn: {**c, "connections": {p: [to.get(x, x) for x in v] for p, v in c["connections"].items()}} for cn, c in cells.items()}

    # the cells that somebody reads, over any number of others
    names, wires = [*ports, *nets], [v["bits"] for g in (ports, nets) for v in g.values()]
    n = 1 + max([x for v in wires for x in v if x.__class__ is int] + [x for c in cells.values() for v in c["connections"].values() for x in _nets(v)], default=0)
    drv = [None] * n                             # net -> its driver, or a tuple of them
    for cn, c in cells.items():
        d = dirs(c)
        for p, v in c["connections"].items():
            if d.get(p) != "input":
                for x in _nets(v):
                    o = drv[x]
                    drv[x] = cn if o is None or o == cn else (*o, cn) if o.__class__ is tuple else (o, cn)
    kept = {}

    def drivers(v):
        for o in _of(drv.__getitem__, v):
            if o.__class__ is tuple:
                yield from o
            elif o is not None:
                yield o
    todo = [cn for cn, c in cells.items() if stays(M, c, kept)]
    for g in (ports, nets):
        for v in g.values():
            if v.get("direction", "input") != "input" or _keep(v):
                todo += drivers(v["bits"])
    live = set(todo)
    while todo:
        c = cells[todo.pop()]
        d = dirs(c)
        for p, v in c["connections"].items():
            if d.get(p) != "output":
                new = {o for o in drivers(v) if o not in live}
                live |= new
                todo += new
    del drv

    # the wire that stands for a net, and where the net is in it. At first the one that Yosys would read first
    wire, pos = [None] * n, array.array("i", [0]) * n
    for w in [*range(len(ports)), *range(len(names) - 1, len(ports) - 1, -1)]:
        for i, x in enumerate(wires[w]):
            if x.__class__ is int and wire[x] is None:
                wire[x], pos[x] = w, i
    for c in reversed(cells.values()):
        for v in reversed(c["connections"].values()):
            if None in _of(wire.__getitem__, v):
                for x in _nets(v):
                    if wire[x] is None:
                        wire[x] = len(names)
                        names.append(f"$net${x}")
                        wires.append([x])
    cells = {cn: cells[cn] for cn in sorted(live, key=_id)}

    # Then, if it has names from the source: that of an input of the design; the first one of what a register or memory
    # puts out; the name of all bits that a cell puts out at one port; the first one. Otherwise the name with more
    # attributes, the lower one in the alphabet
    reg, outs = bytearray(n), {}
    for cn, c in cells.items():
        d = dirs(c)
        for p, v in c["connections"].items():
            if d.get(p) != "input" and v:
                outs.setdefault(v[0], []).append(v)
                if c["type"] in REG:
                    for x in _nets(v):
                        reg[x] = 1
    rows = [T["netnames"].get(nm, {}) for nm in names]
    src = [nm[0] != "$" for nm in names]
    inp = [w < len(ports) and ports[nm]["direction"] == "input" for w, nm in enumerate(names)]
    whole = [i or s and v != [] and v in outs.get(v[0], ()) for s, i, v in zip(src, inp, wires)]
    rank = [(src[w], whole[w], w < len(ports) and not inp[w], len(rows[w].get("attributes", {}).keys() - {"src", "hdlname", "scopename", "unused_bits", "init", "submod"}))
            for w in range(len(names))]
    first, full = wire[:], {}                    # full: the first net of all that a cell puts out at a port -> their wire
    for w in sorted(sorted(range(len(names)), key=lambda w: _id(names[w]), reverse=True), key=rank.__getitem__):
        if whole[w] and src[w] and not inp[w]:
            full[wires[w][0]] = w
        for i, x in enumerate(wires[w]):
            if x.__class__ is int:
                f = first[x]
                if not src[f] or src[w] and not (inp[f] or reg[x] or whole[f] >= whole[w]):
                    wire[x], pos[x] = w, i
    del first, reg, rank, outs

    # the partition that drives a net, the only one that reads it (from 1; MANY: several, or the world outside)
    parts = {}
    for cn, c in cells.items():
        parts.setdefault(c["attributes"]["submod"], []).append(cn)
    order = sorted(parts)
    by, rd, shared = array.array("i", [0]) * n, array.array("i", [0]) * n, {}
    for q in ports.values():
        for x in _nets(q["bits"]):
            if q["direction"] != "output":
                by[x] = MANY
            if q["direction"] != "input":
                rd[x] = MANY
    for k, q in enumerate(order, 1):
        for cn in parts[q]:
            d = dirs(cells[cn])
            for p, v in cells[cn]["connections"].items():
                if d.get(p) != "input":
                    for x in _nets(v):
                        if by[x] not in (0, k):
                            shared.setdefault(x, {by[x]}).add(k)
                        by[x] = k
                if d.get(p) != "output":
                    for x in _nets(v):
                        if rd[x] != k:
                            rd[x] = MANY if rd[x] else k
    if shared:
        x = min(shared)
        raise Shared(f"net {names[wire[x]]} is driven " + ("in several partitions" if MANY not in shared[x] else "inside the design, and it is an input"),
                     [[order[k - 1] for k in sorted(g)] for g in {frozenset(s - {MANY}) for s in shared.values()} if len(g) > 1])

    # output ports: per port of a cell the nets that others read. If that makes no difference for the size of a message, also those that
    # only the partition itself reads, or a bus would be in pieces there
    port, groups, vec = array.array("i", [0]) * n, [None], [None]     # net -> output port (from 1)
    for k, q in enumerate(order, 1):
        for cn in parts[q]:
            d = dirs(cells[cn])
            for p, v in cells[cn]["connections"].items():
                if d.get(p) == "input":
                    continue
                need = [x for x in dict.fromkeys(_nets(v)) if rd[x] not in (0, k) and not port[x]]
                if not need:
                    continue
                more = [x for x in dict.fromkeys(_nets(v)) if rd[x] and not port[x]]
                if (len(more) + 63) // 64 == (len(need) + 63) // 64:
                    need = more
                sub = {}
                if split and f"{cn}|{p}" in split:
                    sub = {v[i]: j for j, ix in enumerate(split[f"{cn}|{p}"]) for i in ix if i < len(v)}
                gs = {}
                for x in need:
                    gs.setdefault((1, x) if x in single else (0, sub.get(x, -1)), []).append(x)
                for g in sorted(gs):
                    for x in gs[g]:
                        port[x] = len(groups)
                    groups.append(gs[g])
                    vec.append(v)
    piece = {}

    def pieces(w):
        "Which bits of a wire that others drive are one input port: all, but for bits of their own and splits."
        if w not in piece:
            run, k, last = [], 0, None
            for x in wires[w]:
                now = -x if x in single else port[x] if split and x.__class__ is int else 0
                k += now != last
                last = now
                run.append(k)
            piece[w] = run
        return piece[w]

    # the modules, with nets of their own
    lid, ints, tops, new = [None] * n, [], {}, n
    for k, q in enumerate(order, 1):
        seen, C = [], {}                         # its nets, in the order of their use
        for cn in parts[q]:
            c = cells.pop(cn)
            con = {}
            for p, v in c["connections"].items():
                try:
                    u = [lid[x] for x in v]
                except TypeError:
                    u = [lid[x] if x.__class__ is int else x for x in v]
                if None in u:
                    for i, x in enumerate(v):
                        if u[i] is None:
                            if lid[x] is None:
                                if len(seen) + 2 >= len(ints):    # (one object per number)
                                    ints.extend(range(len(ints), 2 * len(ints) + 1000))
                                lid[x] = ints[len(seen) + 2]
                                seen.append(x)
                            u[i] = lid[x]
                con[p] = u
            C[cn] = {**c, "attributes": {a: b for a, b in c["attributes"].items() if a != "submod"}, "connections": con}
        W = {}                                   # its wires: (kind, which one) -> nets
        for x in seen:
            w = wire[x]
            W.setdefault(("o", port[x]) if port[x] and by[x] == k else ("i", w, pieces(w)[pos[x]]) if by[x] not in (0, k) else ("w", w), []).append(x)
        nb, P, N, con = len(seen) + 2, {}, {}, {}
        for key, xs in W.items():
            if key[0] == "o":
                bits, v = groups[key[1]], vec[key[1]]
                w, lo = wire[bits[0]], pos[bits[0]]
                if wires[w] != v and v[0] in full and wires[full[v[0]]] == v:      # (rather the name of all that the cell puts out)
                    w, lo = full[v[0]], v.index(bits[0])
                nm = slice_of(names[w], rows[w], lo, len(bits)) if wires[w][lo:lo + len(bits)] == bits else "$"
                there, here = bits, [lid[x] for x in bits]
            else:
                w = key[1]
                lo, hi = min(map(pos.__getitem__, xs)), max(map(pos.__getitem__, xs))
                nm = slice_of(names[w], rows[w], lo, hi + 1 - lo)
                there, here = ["x"] * (hi + 1 - lo), [None] * (hi + 1 - lo)
                for x in xs:
                    there[pos[x] - lo], here[pos[x] - lo] = x, lid[x]
                for i, x in enumerate(here):
                    if x is None:
                        here[i], nb = nb, nb + 1
            if nm == "$" or nm[0] == "$" and key[0] != "w" or nm in N:
                nm = f"$n{len(N)}"
            N[nm] = {"hide_name": int(nm[0] == "$"), "bits": here, "attributes": {}}
            if key[0] != "w":
                P[nm] = {"direction": "output" if key[0] == "o" else "input", "bits": here}
                con[nm] = there
        for x in seen:
            lid[x] = None
        mn = f"{top}_{q}"
        if mn in M:
            raise SystemExit(f"the module {mn} of the design has the name of a partition")
        M[mn] = {"attributes": {}, "ports": P, "cells": C, "netnames": N}
        tops[mn] = {"hide_name": 0, "type": mn, "parameters": {}, "attributes": {}, "port_directions": {p: v["direction"] for p, v in P.items()}, "connections": con}
    N = {nm: {**T["netnames"].get(nm, {}), "bits": v["bits"]} for nm, v in ports.items()}
    for w in {w for c in tops.values() for v in c["connections"].values() for w in _of(wire.__getitem__, v)}:
        N.setdefault(names[w], {"hide_name": int(not src[w]), "bits": wires[w], "attributes": {}})
    M[top] = {**T, "ports": ports, "cells": {cn: tops[cn] for cn in sorted(tops, key=_id)}, "netnames": N}
    return {"modules": {mn: M[mn] for mn in sorted(M, key=_id)}}
