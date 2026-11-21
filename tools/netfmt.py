"""Shared writer for the hdlpdes netlist format (see docs/NETLIST_FORMAT.md)."""

CLOCK_NAMES = ("clk", "clock", "CLK", "CK")
RESET_HIGH = ("rst", "reset", "RST", "RESET")
RESET_LOW = ("rst_n", "resetn", "reset_n", "rstn", "RST_N", "RESETN")


class Netlist:
    def __init__(self, name):
        self.name = name
        self.nets = 0
        self.names = {}        # net -> name (ports only)
        self.consts = {}       # net -> 0/1
        self.inputs = []       # (net, name)
        self.outputs = []      # (net, name)
        self.gates = []        # (type, out, [ins])
        self.clock = None
        self.reset = None      # (net, active_level)

    def new_net(self):
        n = self.nets
        self.nets += 1
        return n

    def const_net(self, v):
        for n, cv in self.consts.items():
            if cv == v:
                return n
        n = self.new_net()
        self.consts[n] = v
        return n

    def add_input(self, net, name):
        self.inputs.append((net, name))
        base = name.split("[")[0]
        if base in CLOCK_NAMES and self.clock is None:
            self.clock = net
        elif base in RESET_HIGH and self.reset is None:
            self.reset = (net, 1)
        elif base in RESET_LOW and self.reset is None:
            self.reset = (net, 0)

    def write(self, path):
        driven = {g[1] for g in self.gates}
        dup = len(driven) != len(self.gates)
        if dup:
            raise SystemExit("netlist has multiply-driven nets")
        with open(path, "w") as f:
            f.write("hdlpdes-netlist 1\n")
            f.write(f"design {self.name}\n")
            f.write(f"nets {self.nets}\n")
            for n, v in sorted(self.consts.items()):
                f.write(f"const {n} {v}\n")
            for n, nm in self.inputs:
                f.write(f"input {n} {nm}\n")
            for n, nm in self.outputs:
                f.write(f"output {n} {nm}\n")
            if self.clock is not None:
                f.write(f"clock {self.clock}\n")
            if self.reset is not None:
                f.write(f"reset {self.reset[0]} {self.reset[1]}\n")
            for t, o, ins in self.gates:
                f.write(f"g {t} {o} {' '.join(map(str, ins))}\n")
        nff = sum(1 for g in self.gates if g[0] in ("DFF", "DFFN"))
        print(f"{path}: {self.nets} nets, {len(self.gates)} gates ({nff} flops), "
              f"{len(self.inputs)} inputs, {len(self.outputs)} outputs")
