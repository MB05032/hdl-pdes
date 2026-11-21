#!/usr/bin/env python3
"""Convert an ISCAS'85/'89 .bench netlist to the hdlpdes format.

ISCAS'89 flops have an implicit global clock; a `clk` input is added.
"""
import os
import re
import sys

from netfmt import Netlist

GATES = {"AND": "AND", "NAND": "NAND", "OR": "OR", "NOR": "NOR", "XOR": "XOR",
         "XNOR": "XNOR", "NOT": "NOT", "BUFF": "BUF", "BUF": "BUF", "DFF": "DFF"}


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: bench2net.py <in.bench> <out.net>")
    src, out = sys.argv[1:]
    nl = Netlist(os.path.splitext(os.path.basename(src))[0])
    ids = {}

    def net(name):
        if name not in ids:
            ids[name] = nl.new_net()
        return ids[name]

    clk = None
    for line in open(src):
        line = line.split("#")[0].strip()
        if not line:
            continue
        m = re.match(r"(INPUT|OUTPUT)\((\S+)\)$", line)
        if m:
            if m.group(1) == "INPUT":
                nl.add_input(net(m.group(2)), m.group(2))
            else:
                nl.outputs.append((net(m.group(2)), m.group(2)))
            continue
        m = re.match(r"(\S+)\s*=\s*(\w+)\((.*)\)$", line)
        if not m:
            sys.exit(f"cannot parse: {line}")
        o, g, args = m.group(1), m.group(2).upper(), [a.strip() for a in m.group(3).split(",")]
        if g not in GATES:
            sys.exit(f"unknown gate {g}")
        if g == "DFF":
            if clk is None:
                clk = nl.new_net()
                nl.add_input(clk, "clk")
            nl.gates.append(("DFF", net(o), [net(args[0]), clk]))
        else:
            nl.gates.append((GATES[g], net(o), [net(a) for a in args]))
    nl.write(out)


if __name__ == "__main__":
    main()
