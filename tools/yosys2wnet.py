#!/usr/bin/env python3
"""Convert a flattened word-level yosys JSON netlist (tools/synth_word.sh) to the
hdlpdes word-level netlist format (version 2, see docs/NETLIST_FORMAT.md).

Every cell output port becomes one net (at most 64 bits wide). A cell input is an
*operand*: a concatenation of slices of nets, so yosys's arbitrary bit wiring needs
no extra cells. Memories become an array of word nets driven by a MEMWR cell and
read by MEMRD cells.
"""
import collections
import json
import sys

from netfmt import CLOCK_NAMES, RESET_HIGH, RESET_LOW

UNARY = {"$not": "NOT", "$pos": "POS", "$neg": "NEG", "$logic_not": "LNOT",
         "$reduce_and": "RAND", "$reduce_or": "ROR", "$reduce_bool": "ROR",
         "$reduce_xor": "RXOR", "$reduce_xnor": "RXNOR"}
BINARY = {"$and": "AND", "$or": "OR", "$xor": "XOR", "$xnor": "XNOR",
          "$add": "ADD", "$sub": "SUB", "$mul": "MUL", "$div": "DIV", "$mod": "MOD",
          "$shl": "SHL", "$sshl": "SHL", "$shr": "SHR", "$sshr": "SSHR",
          "$shift": "SHIFT", "$shiftx": "SHIFTX",
          "$eq": "EQ", "$eqx": "EQ", "$ne": "NE", "$nex": "NE",
          "$lt": "LT", "$le": "LE", "$gt": "GT", "$ge": "GE",
          "$logic_and": "LAND", "$logic_or": "LOR"}
MAXW = 64


def pint(s):
    return int(s, 2) if isinstance(s, str) else int(s)


class W:
    def __init__(self, name):
        self.name = name
        self.width = []          # per net
        self.bit = {}            # yosys bit id -> (net, offset)
        self.consts = {}         # (width, value) -> net
        self.inputs = []         # (net, name)
        self.outputs = []        # (name, operand)
        self.mems = []           # (base, size, width, offset)
        self.inits = []          # (net, value)
        self.cells = []          # (type, out, flags, mem, [operands])
        self.paths = []          # per cell: hierarchical instance path ("" = top)
        self.netname = {}        # net -> public name
        self.clock = None
        self.reset = None
        self.undriven = 0

    def new_net(self, w):
        if w > MAXW:
            raise SystemExit(f"net wider than {MAXW} bits ({w})")
        self.width.append(w)
        return len(self.width) - 1

    def define(self, bits):
        n = self.new_net(len(bits))
        for i, b in enumerate(bits):
            if isinstance(b, int):
                self.bit[b] = (n, i)
        return n

    def const(self, w, v):
        key = (w, v)
        if key not in self.consts:
            self.consts[key] = self.new_net(w)
        return self.consts[key]

    def operand(self, bits):
        """Bits (LSB first) -> list of (net, lo, width) chunks."""
        chunks = []
        i = 0
        while i < len(bits):
            b = bits[i]
            if not isinstance(b, int) or b not in self.bit:
                if isinstance(b, int):
                    self.undriven += 1
                j, v = i, 0
                while j < len(bits) and j - i < MAXW and (not isinstance(bits[j], int) or bits[j] not in self.bit):
                    if bits[j] == "1":
                        v |= 1 << (j - i)
                    j += 1
                chunks.append((self.const(j - i, v), 0, j - i))
                i = j
                continue
            n, lo = self.bit[b]
            j = i + 1
            while (j < len(bits) and isinstance(bits[j], int) and self.bit.get(bits[j]) == (n, lo + j - i)):
                j += 1
            chunks.append((n, lo, j - i))
            i = j
        return chunks


def fmt_op(w, chunks):
    return " ".join(str(n) if (lo == 0 and k == w.width[n]) else f"{n}:{lo}:{k}"
                    for n, lo, k in chunks)


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: yosys2wnet.py <in.json> <top> <out.net>")
    src, top, out = sys.argv[1:]
    mod = json.load(open(src))["modules"][top]
    w = W(top)

    for pname, p in mod["ports"].items():
        if p["direction"] == "input":
            bits = p["bits"]
            # wide ports are split into <=64-bit input nets (stimulus is per bit index)
            for lo in range(0, len(bits), MAXW):
                part = bits[lo:lo + MAXW]
                n = w.define(part)
                w.inputs.append((n, pname if len(bits) <= MAXW else f"{pname}[{lo + len(part) - 1}:{lo}]"))
            if len(bits) == 1:
                if pname in CLOCK_NAMES and w.clock is None:
                    w.clock = n
                elif pname in RESET_HIGH and w.reset is None:
                    w.reset = (n, 1)
                elif pname in RESET_LOW and w.reset is None:
                    w.reset = (n, 0)
        elif p["direction"] != "output":
            sys.exit(f"unsupported port direction {p['direction']}")

    # Public (user-visible) net names, by bit: used to name nets and to place cells
    # whose own name lost the hierarchy (registers re-sliced by yosys).
    pubname = {}
    for nm, v in sorted(mod["netnames"].items(), key=lambda x: (len(x[0]), x[0])):
        if v.get("hide_name"):
            continue
        for b in v["bits"]:
            if isinstance(b, int) and b not in pubname:
                pubname[b] = nm

    def cell_path(cname, outbits):
        if cname.startswith("$flatten\\"):
            inst = cname[len("$flatten\\"):]
            inst = inst[:inst.rfind(".$")] if ".$" in inst else inst[:inst.rfind(".")]
            return inst.replace("\\", "")
        if not cname.startswith("$"):
            return cname.replace("\\", "").rpartition(".")[0]
        for b in outbits:
            if isinstance(b, int) and b in pubname:
                return pubname[b].rpartition(".")[0]
        return None

    # Pass 1: define every cell output net (so operands can refer to any of them).
    cells = list(mod["cells"].items())
    memports = {}
    for cname, c in cells:
        t, con, par = c["type"], c["connections"], c["parameters"]
        if t == "$mem_v2":
            size, width = pint(par["SIZE"]), pint(par["WIDTH"])
            nrd, nwr = pint(par["RD_PORTS"]), pint(par["WR_PORTS"])
            if nwr != 1:
                sys.exit(f"{cname}: memories with {nwr} write ports are not supported")
            if nrd and pint(par["RD_CLK_ENABLE"]):
                sys.exit(f"{cname}: synchronous read ports are not supported")
            if width > MAXW:
                sys.exit(f"{cname}: memory width {width} > {MAXW}")
            base = len(w.width)
            for _ in range(size):
                w.new_net(width)
            init = par.get("INIT", "")
            if isinstance(init, str) and set(init) <= {"0", "1"} and "1" in init:
                bits = init[::-1]
                for i in range(size):
                    v = int(bits[i * width:(i + 1) * width][::-1], 2)
                    if v:
                        w.inits.append((base + i, v))
            rd = [w.define(con["RD_DATA"][i * width:(i + 1) * width]) for i in range(nrd)]
            memports[cname] = (len(w.mems), rd)
            w.mems.append((base, size, width, pint(par["OFFSET"])))
        elif t in ("$dff",):
            w.define(con["Q"])
        elif t in UNARY or t in BINARY or t in ("$mux", "$pmux", "$bmux", "$concat", "$slice"):
            w.define(con["Y"])
        else:
            sys.exit(f"unsupported cell {t} ({cname})")

    # Pass 2: cells with operands.
    def flags(par, *keys):
        f = "".join(ch for k, ch in zip(keys, "st") if pint(par.get(k, "0")))
        return f or "-"

    for cname, c in cells:
        t, con, par = c["type"], c["connections"], c["parameters"]
        op = w.operand
        if t == "$mem_v2":
            mid, rd = memports[cname]
            base, size, width, _ = w.mems[mid]
            mp = cell_path(cname, con["RD_DATA"]) or ""
            ab = pint(par["ABITS"])
            clk = op(con["WR_CLK"])
            fl = "-" if pint(par["WR_CLK_POLARITY"]) else "n"
            w.cells.append(("MEMWR", base, fl, mid,
                            [op(con["WR_ADDR"][:ab]), op(con["WR_DATA"][:width]),
                             op(con["WR_EN"][:width]), clk]))
            w.paths.append(mp)
            for i, n in enumerate(rd):
                w.cells.append(("MEMRD", n, "-", mid, [op(con["RD_ADDR"][i * ab:(i + 1) * ab])]))
                w.paths.append(mp)
            continue
        if t == "$dff":
            q = w.bit[con["Q"][0]][0]
            typ = "DFF" if pint(par["CLK_POLARITY"]) else "DFFN"
            w.cells.append((typ, q, "-", -1, [op(con["D"]), op(con["CLK"])]))
            w.paths.append(cell_path(cname, con["Q"]))
            continue
        y = w.bit[con["Y"][0]][0]
        if t in UNARY:
            w.cells.append((UNARY[t], y, flags(par, "A_SIGNED"), -1, [op(con["A"])]))
        elif t in BINARY:
            w.cells.append((BINARY[t], y, flags(par, "A_SIGNED", "B_SIGNED"), -1,
                            [op(con["A"]), op(con["B"])]))
        elif t in ("$mux", "$pmux"):
            w.cells.append((t[1:].upper(), y, "-", -1, [op(con["A"]), op(con["B"]), op(con["S"])]))
        elif t == "$bmux":
            w.cells.append(("BMUX", y, "-", -1, [op(con["A"]), op(con["S"])]))
        elif t == "$concat":
            w.cells.append(("BUF", y, "-", -1, [op(con["A"] + con["B"])]))
        elif t == "$slice":
            o, yw = pint(par["OFFSET"]), pint(par["Y_WIDTH"])
            w.cells.append(("BUF", y, "-", -1, [op(con["A"][o:o + yw])]))
        w.paths.append(cell_path(cname, con["Y"]))

    for pname, p in mod["ports"].items():
        if p["direction"] == "output":
            w.outputs.append((pname, w.operand(p["bits"])))

    # Cells whose path is still unknown take the most common path among the cells
    # driving their operands (iterated, since those may be unknown too).
    driver = {}
    for ci, c in enumerate(w.cells):
        driver[c[1]] = ci
    for _ in range(4):
        for ci, c in enumerate(w.cells):
            if w.paths[ci] is not None:
                continue
            votes = collections.Counter(w.paths[driver[n]] for x in c[4] for n, _, _ in x
                                        if n in driver and w.paths[driver[n]] is not None)
            if votes:
                w.paths[ci] = votes.most_common(1)[0][0]
    w.paths = [p or "" for p in w.paths]
    for b, (n, lo) in w.bit.items():
        if lo == 0 and b in pubname and n not in w.netname:
            w.netname[n] = pubname[b]

    # The interpreted kernels sample a register's inputs as they were before the time step.
    # On a clock made by other registers that differs from Verilog, where the register sees
    # the new values of the registers that change together with its clock.
    inputs = {n for n, _ in w.inputs}
    derived = [ci for ci, c in enumerate(w.cells) if c[0] in ("DFF", "DFFN", "MEMWR")
               and not (len(c[4][-1]) == 1 and c[4][-1][0][0] in inputs)]
    if derived:
        print(f"warning: {top}: {len(derived)} registers or memory write ports on clocks that are not inputs "
              f"(e.g. in {w.paths[derived[0]] or 'the top level'}). Where registers make the clock, the interpreted "
              "kernels sample data from before the time step, unlike Verilog (docs/NETLIST_FORMAT.md, "
              "Limitations). Use tools/gsplit.py for designs with derived clocks.", file=sys.stderr)

    with open(out, "w") as f:
        f.write("hdlpdes-netlist 2\n")
        f.write(f"design {top}\n")
        f.write(f"nets {len(w.width)}\n")
        for n, k in enumerate(w.width):
            if k != 1:
                f.write(f"width {n} {k}\n")
        for (k, v), n in sorted(w.consts.items(), key=lambda x: x[1]):
            f.write(f"const {n} {v:x}\n")
        for n, nm in w.inputs:
            f.write(f"input {n} {nm}\n")
        for nm, chunks in w.outputs:
            f.write(f"output {nm} : {fmt_op(w, chunks)}\n")
        if w.clock is not None:
            f.write(f"clock {w.clock}\n")
        if w.reset is not None:
            f.write(f"reset {w.reset[0]} {w.reset[1]}\n")
        for base, size, width, offset in w.mems:
            f.write(f"mem {base} {size} {width} {offset}\n")
        for n, v in w.inits:
            f.write(f"init {n} {v:x}\n")
        for typ, o, fl, mid, ops in w.cells:
            f.write(f"c {typ} {o} {fl} {mid} : {' ; '.join(fmt_op(w, x) for x in ops)}\n")
        # names (optional): instance path per cell, public name per net
        for ci, p in enumerate(w.paths):
            if p:
                f.write(f"path {ci} {p.replace(' ', '_')}\n")
        for n, nm in sorted(w.netname.items()):
            f.write(f"name {n} {nm.replace(' ', '_')}\n")
    nff = sum(1 for c in w.cells if c[0] in ("DFF", "DFFN"))
    bits = sum(w.width[c[1]] for c in w.cells if c[0] in ("DFF", "DFFN"))
    print(f"{out}: {len(w.width)} nets, {len(w.cells)} cells ({nff} registers, {bits} flop bits, "
          f"{len(w.mems)} memories), {len(w.inputs)} inputs, {len(w.outputs)} outputs"
          + (f", {w.undriven} undriven bits tied to 0" if w.undriven else ""))


if __name__ == "__main__":
    main()
