#!/usr/bin/env python3
"""Convert a flattened, gate-mapped yosys JSON netlist to the hdlpdes format."""
import json
import sys

from netfmt import Netlist

CELLS = {
    "$_BUF_": ("BUF", "A"), "$_NOT_": ("NOT", "A"),
    "$_AND_": ("AND", "AB"), "$_NAND_": ("NAND", "AB"),
    "$_OR_": ("OR", "AB"), "$_NOR_": ("NOR", "AB"),
    "$_XOR_": ("XOR", "AB"), "$_XNOR_": ("XNOR", "AB"),
    "$_ANDNOT_": ("ANDNOT", "AB"), "$_ORNOT_": ("ORNOT", "AB"),
    "$_MUX_": ("MUX", "ABS"),
    "$_DFF_P_": ("DFF", "DC"), "$_DFF_N_": ("DFFN", "DC"),
}


def main():
    if len(sys.argv) != 4:
        sys.exit("usage: yosys2net.py <in.json> <top> <out.net>")
    src, top, out = sys.argv[1:]
    mod = json.load(open(src))["modules"][top]
    nl = Netlist(top)
    ids = {}

    def net(bit):
        if bit in ("0", "1"):
            return nl.const_net(int(bit))
        if bit in ("x", "z"):
            return nl.const_net(0)
        if bit not in ids:
            ids[bit] = nl.new_net()
        return ids[bit]

    for pname, p in mod["ports"].items():
        bits = p["bits"]
        for i, b in enumerate(bits):
            nm = pname if len(bits) == 1 else f"{pname}[{i}]"
            if p["direction"] == "input":
                nl.add_input(net(b), nm)
    for pname, p in mod["ports"].items():
        bits = p["bits"]
        if p["direction"] == "output":
            for i, b in enumerate(bits):
                nl.outputs.append((net(b), pname if len(bits) == 1 else f"{pname}[{i}]"))
        elif p["direction"] != "input":
            sys.exit(f"unsupported port direction {p['direction']}")

    for cname, c in mod["cells"].items():
        if c["type"] not in CELLS:
            sys.exit(f"unsupported cell {c['type']} ({cname}); re-run tools/synth.sh")
        t, pins = CELLS[c["type"]]
        ins = [net(c["connections"][p][0]) for p in pins]
        outpin = "Q" if t.startswith("DFF") else "Y"
        nl.gates.append((t, net(c["connections"][outpin][0]), ins))
    nl.write(out)


if __name__ == "__main__":
    main()
