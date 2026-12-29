#!/usr/bin/env python3
"""Random designs, cut at random, against monolithic Verilator.

Every seed gives a small Verilog design: units with registers on both edges, combinational logic, latches and memories; one
or two primary clocks with an uneven ratio, and clocks made from them (dividers, latch-based and plain clock gates, clock
multiplexers, inverters) whose enables come from anywhere. Its units are assigned to partitions at random, sometimes one unit each,
and some are flattened and their registers assigned one by one. The split is built change-gated, with invented change rates and cycles
for its signals (so that tools/regroup.py cuts the logic in ways that no real trace would ask for), and with a check of the gate after
every eval (HDLPDES_GATECHECK, tools/nbagate.py). Its outputs, everything that the partitions publish, and all registers at the end have to be
those of the monolithic model, with every setting of the gate. A difference counts as refused if the run said itself that a reset came
in mid-run, or that the reset at time 0 closed a latch from another partition (tools/gsplit.py).

  tools/fuzz.py [SEED|FROM:TO ...] [--cycles N] [--jobs J] [--keep] [--modes 0,1,3,5] [--only F,...] [--with F,...] [--without F,...]
  tools/fuzz.py --again DIR [--modes ...] [--cycles N]      the design and split in this directory once more, with everything it prints
  tools/fuzz.py --auto ...                                  tools/autosplit.py finds the split instead of chance (a quick search)

A design and its split that fail (or all, with --keep) stay in build/fuzz/SEED, with the messages in log.txt. A cut that the tools
refuse (a combinational loop between partitions, say) counts as refused, not as a failure.
"""
import argparse
import collections
import contextlib
import concurrent.futures
import copy
import gzip
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEATURES = {"neg": 0.35, "lat": 0.35, "mem": 0.35, "div": 0.45, "icg": 0.55, "and": 0.1, "mux": 0.2, "inv": 0.15, "comb": 0.8,
            "clk2": 0.35, "sync": 0.2, "inside": 0.3, "wide": 0.25, "twin": 0.3, "rst": 0.15, "ckd": 0.05, "flat": 0.4, "open": 0, "free": 0, "srst": 0, "pin": 0,
            "ram": 0, "org": 0}
# (how many designs have: registers on falling edges, latches, memories, dividers, clock gates with a latch and without one, clock
# multiplexers, inverted clocks, combinational outputs, a second primary clock, units on two clocks, dividers inside units, signals of
# more than 64 bits, several instances of a unit, resets made by registers, clocks read as data, flattened units; only with --with open:
# units with latches that clocks, registers and inputs from anywhere open, also two of them together; only with --with free: dividers
# without a reset, so that their clocks have edges while everything else is held and in the moment of the release; only with --with srst:
# registers with a synchronous reset, and logic that reads the reset; only with --with pin: data inputs that are clocks, control the
# units that make clocks, or reset registers; only with --with ram: memories with two write ports, one of them for a part of a word, and a
# clocked read port; only with --with org: clock gates with an OR, whose latch is open while the clock is high)


class Sig:
    """A signal inside a unit or between units."""

    def __init__(self, name, w, rank=-1):
        self.name, self.w, self.rank = name, w, rank


class Unit:
    def __init__(self, name):
        self.name, self.ins, self.outs, self.body, self.decl, self.clocks, self.reset, self.of = name, [], [], [], [], [], "rst", name

    def twin(self, name):
        "Another instance of the same module."
        u = copy.copy(self)
        u.name = name
        u.outs = [(p, w, e, name + s[len(self.name):]) for p, w, e, s in self.outs]
        return u


class Gen:
    """One random design: self.text (Verilog), self.units (instance names), self.signals ({hierarchical name: width})."""
    KINDS = ("div", "icg", "and", "mux", "inv", "org")

    def __init__(self, seed, only=(), without=(), also=()):
        self.r = r = random.Random(seed)
        self.name = f"fz{seed}"
        self.f = {k: (k in only if only else bool(p) and r.random() < p or k in also) and k not in without for k, p in FEATURES.items()}
        self.signals = {}
        self.wide = [70, 100, 129] if self.f["wide"] else []
        self.pclk = ["clk"] + (["clkb"] if self.f["clk2"] else [])
        self.ratio = {c: r.choice((1, 1, 2, 3, 5)) for c in self.pclk}
        self.make()

    # ------------------------------------------------------------------ expressions
    def lit(self, w):
        return f"{w}'h{self.r.getrandbits(w):x}"

    def fit(self, s, w):
        "Signal s as a value of w bits."
        r = self.r
        if s.w == w:
            k = r.randrange(w)
            return s.name if not k or r.random() < 0.6 else f"{{{s.name}[{k - 1}:0], {s.name}[{w - 1}:{k}]}}"
        if s.w > w:
            lo = r.randrange(s.w - w + 1)
            return f"{s.name}[{lo + w - 1}:{lo}]" if w > 1 else f"{s.name}[{lo}]"
        if s.w == 1 and r.random() < 0.5:
            return f"{{{w}{{{s.name}}}}}"
        return f"{{{w - s.w}'h0, {s.name}}}" if r.random() < 0.5 else f"{{{s.name}, {self.lit(w - s.w)}}}"

    def expr(self, w, sigs, depth):
        r = self.r
        if depth <= 0 or r.random() < 0.12:
            return self.fit(r.choice(sigs), w) if sigs and r.random() < 0.93 else self.lit(w)
        x = r.random()
        if w == 1 and x < 0.7:
            v = r.choice((1, 3, 4, 8, 13))
            a, b = self.expr(v, sigs, depth - 1), self.expr(v, sigs, depth - 1)
            return r.choice((f"(({a}) == ({b}))", f"(({a}) < ({b}))", f"(^({a}))", f"(|({a}))", f"(&({a}))", f"(({a}) != ({b}))"))
        a = self.expr(w, sigs, depth - 1)
        if x < 0.2:
            return f"({self.cond(sigs, depth - 1)} ? {a} : {self.expr(w, sigs, depth - 1)})"
        if x < 0.27:
            return f"(~{a})"
        if x < 0.32 and w <= 32:
            return f"({a} * {self.lit(w)})"
        return f"({a} {r.choice(('+', '^', '^', '&', '|', '-'))} {self.expr(w, sigs, depth - 1)})"

    def cond(self, sigs, depth=1):
        return self.expr(1, sigs, depth)

    # ------------------------------------------------------------------ units
    def port(self, u, s, cache):
        "The input port of unit u for signal s of the top level."
        if s.name not in cache:
            p = Sig(f"i{len(cache)}", s.w)
            cache[s.name] = p
            u.ins.append((p.name, s.w, s.name))
        return cache[s.name]

    def clocked(self, u, ck, edge, regs, sigs, rst):
        """An always block on a clock that sets these registers."""
        r = self.r
        L = [f"  always @({edge} {ck}{'' if self.f['srst'] and r.random() < 0.5 else f' or posedge {rst}'})", f"    if ({rst}) begin"]
        L += [f"      {q.name} <= {self.lit(q.w)};" for q in regs]
        L += ["    end else begin"]
        todo = list(regs)

        def stmts(qs, ind):
            while qs:
                n = r.randint(1, len(qs))
                g, qs = qs[:n], qs[n:]
                x = r.random()
                if x < 0.4 and len(ind) < 12:
                    L.append(f"{ind}if ({self.cond(sigs, 2)}) begin")
                    stmts(g, ind + "  ")
                    if r.random() < 0.4:
                        L.append(f"{ind}end else begin")
                        stmts([q for q in g if r.random() < 0.7], ind + "  ")
                    L.append(f"{ind}end")
                else:
                    for q in g:
                        L.append(f"{ind}{q.name} <= {self.expr(q.w, sigs, r.randint(1, 3))};")
        stmts(todo, "      ")
        u.body += L + ["    end"]

    def comb(self, u, n, sigs):
        """Combinational variables from signals: a mix of assignments and blocks, in which some are used again and set twice."""
        r, new = self.r, []
        for k in range(n):
            if r.random() < 0.4:
                q = Sig(f"w{len(u.decl)}", r.choice([1, 4, 8, 16, 32, 40] + self.wide))
                u.decl.append(f"  wire [{q.w - 1}:0] {q.name};" if q.w > 1 else f"  wire {q.name};")
                u.body.append(f"  assign {q.name} = {self.expr(q.w, sigs + new, r.randint(1, 4))};")
                new.append(q)
                continue
            vs = []
            for _ in range(r.randint(2, 5)):
                vs.append(Sig(f"v{len(u.decl)}", r.choice([1, 3, 8, 17, 32, 64] + self.wide)))
                u.decl.append(f"  reg [{vs[-1].w - 1}:0] {vs[-1].name};" if vs[-1].w > 1 else f"  reg {vs[-1].name};")
            L, have = ["  always @* begin"], []
            for v in vs:
                L.append(f"    {v.name} = {self.expr(v.w, sigs + new + have, r.randint(1, 3))};")
                have.append(v)
            if r.random() < 0.6:
                a, b = r.sample(vs, 2)
                L.append(f"    if ({self.cond(sigs + new + have, 2)}) begin")
                L.append(f"      {a.name} = {self.expr(a.w, sigs + new + have, 2)};")
                L.append("    end else begin")
                L.append(f"      {b.name} = {self.expr(b.w, sigs + new + have, 2)};")
                L.append("    end")
            u.body += L + ["  end"]
            new += vs
        return new

    def unit(self, i, cks, pool, late):
        """A unit with registers. cks: clocks of the top level, pool: the signals that it can read at once (rank < i), late: the
        registered outputs of all units."""
        r, f = self.r, self.f
        u, cache = Unit(f"u{i}"), {}
        mine = r.sample(cks, 2) if f["sync"] and len(cks) > 1 and r.random() < 0.5 else [r.choice(cks)]
        u.clocks, u.reset = mine, r.choice(self.resets)
        ckp = [f"ck{k}" for k in range(len(mine))]
        ins = [self.port(u, s, cache) for s in r.sample(pool, min(len(pool), r.randint(1, 3)))] + \
              [self.port(u, s, cache) for s in r.sample(late, min(len(late), r.randint(1, 3)))]
        dck = None
        if f["inside"] and r.random() < 0.5:             # a divider of its own
            u.decl += ["  reg [1:0] dc;", "  reg dck;"]
            u.body += [f"  always @(posedge {ckp[0]} or posedge rst)", "    if (rst) begin dc <= 2'd0; dck <= 1'b0; end",
                       f"    else if (dc == 2'd{r.randint(0, 2)}) begin dc <= 2'd0; dck <= ~dck; end else dc <= dc + 2'd1;"]
            dck = "dck"
        regs, blocks = [], []
        for k in range(r.randint(1, 3)):
            qs = []
            for _ in range(r.randint(1, 4)):
                qs.append(Sig(f"r{len(u.decl)}", r.choice([1, 2, 5, 8, 16, 32, 48] + self.wide)))
                u.decl.append(f"  reg [{qs[-1].w - 1}:0] {qs[-1].name};" if qs[-1].w > 1 else f"  reg {qs[-1].name};")
            c = r.choice(ckp + [dck] * bool(dck))
            blocks.append((c, "negedge" if f["neg"] and r.random() < 0.3 else "posedge", qs))
            regs += qs
        lfsr = Sig("s0", 32)                             # (something that moves)
        u.decl.append("  reg [31:0] s0;")
        u.body += [f"  always @(posedge {ckp[0]} or posedge rst)", f"    if (rst) s0 <= {self.lit(32)}; else s0 <= s0 * 32'd1664525 + 32'd1013904223;"]
        src = regs + [lfsr] + ins
        ws = self.comb(u, r.randint(1, 4), src)
        if f["lat"] and r.random() < 0.6:
            for _ in range(r.randint(1, 2)):
                q = Sig(f"l{len(u.decl)}", r.choice((1, 8, 32)))
                u.decl.append(f"  reg [{q.w - 1}:0] {q.name};" if q.w > 1 else f"  reg {q.name};")
                bit = r.choice([x for x in regs + ins])
                en = r.choice((ckp[-1], "!" + ckp[-1], self.fit(bit, 1), "!" + self.fit(bit, 1)))
                u.body.append(f"  always @* if ({en}) {q.name} = {self.expr(q.w, src, 2)};")
                ws.append(q)
        if f["mem"] and r.random() < 0.6:
            w, a = r.choice((4, 8, 32, 70)), r.choice((2, 4, 6))
            u.decl += [f"  reg [{w - 1}:0] m [0:{(1 << a) - 1}];", f"  wire [{w - 1}:0] mr;"]
            u.body += [f"  always @(posedge {r.choice(ckp)}) if ({self.cond(src, 2)}) m[{self.expr(a, src, 1)}] <= {self.expr(w, src, 2)};",
                       f"  assign mr = m[{self.expr(a, src, 1)}];"]
            ws.append(Sig("mr", w))
        if f["ram"] and r.random() < 0.7:
            w, a = r.choice((4, 8, 32, 70)), r.choice((2, 4, 6))
            u.decl += [f"  reg [{w - 1}:0] n [0:{(1 << a) - 1}];", f"  reg [{w - 1}:0] nr;"]
            u.body += [f"  always @(posedge {r.choice(ckp)}) begin", f"    if ({self.cond(src, 2)}) n[{self.expr(a, src, 1)}] <= {self.expr(w, src, 2)};",
                       f"    if ({self.cond(src, 2)}) n[{self.expr(a, src, 1)}][{w // 2 - 1}:0] <= {self.expr(w // 2, src, 2)};", "  end",
                       f"  always @(posedge {r.choice(ckp)}) if ({self.cond(src, 2)}) nr <= n[{self.expr(a, src, 1)}];"]
            ws.append(Sig("nr", w))
        for c, e, qs in blocks:
            self.clocked(u, c, e, qs, src + ws, "rst")
        rk = [Sig(f"{u.name}_q", r.choice((8, 16, 32))), Sig(f"{u.name}_e", 1)]
        u.outs += [("q", rk[0].w, self.expr(rk[0].w, regs + [lfsr], 1), rk[0].name), ("e", 1, self.fit(r.choice(regs + [lfsr]), 1), rk[1].name)]
        out = []
        if f["comb"]:
            for k in range(r.randint(1, 2)):
                w = r.choice([1, 8, 32] + self.wide[1:2])
                out.append(Sig(f"{u.name}_c{k}", w, i))
                u.outs.append((f"c{k}", w, self.expr(w, src + ws, 2), out[-1].name))
        u.outs.append(("o", 32, " ^ ".join(self.expr(32, [s], 0) if s.w == 32 else f"{{{32 - s.w}'h0, {s.name}}}" if s.w < 32 else f"{s.name}[31:0]" for s in regs + ws), f"{u.name}_o"))
        for s in regs + ws + [lfsr]:
            self.signals[f"{u.name}.{s.name}"] = s.w
        return u, out

    def latches(self, i, cks, sigs):
        "A unit with latches that clocks (as levels) and other signals open, and a register that samples them: (unit, its outputs)."
        r, u, cache, n = self.r, Unit(f"l{i}"), {}, self.r.randint(1, 2)
        u.clocks = [r.choice(cks) for _ in range(n + 1)]
        ins = [self.port(u, s, cache) for s in r.sample(sigs, min(len(sigs), r.randint(2, 4)))]
        q, hs = Sig("r0", 16), []
        for k in range(r.randint(1, 3)):
            a, b = (r.choice([f"ck{j}" for j in range(n)] * 2 + [self.fit(s, 1) for s in ins + [q]]) for _ in "ab")
            h = Sig(f"h{k}", r.choice((1, 8, 32)))
            u.decl.append(f"  reg [{h.w - 1}:0] {h.name};" if h.w > 1 else f"  reg {h.name};")
            u.body.append(f"  always @* if ({r.choice((a, a, '!' + a, '!' + a, f'({a} & {b})', f'({a} & !{b})', f'({a} | {b})'))}) "
                          f"{h.name} = {self.expr(h.w, ins + [q] + hs, 1)};")
            hs.append(h)
        u.decl.append("  reg [15:0] r0;")
        u.body += [f"  always @(posedge ck{n} or posedge rst)", f"    if (rst) r0 <= {self.lit(16)}; else r0 <= {self.expr(16, ins + [q] + hs, 2)};"]
        out = [Sig(f"{u.name}_x{k}", h.w) for k, h in enumerate(hs)]
        u.outs = [(f"x{k}", h.w, h.name, o.name) for k, (h, o) in enumerate(zip(hs, out))] + [("o", 32, " ^ ".join(self.fit(s, 32) for s in hs + [q]), f"{u.name}_o")]
        for s in hs + [q]:
            self.signals[f"{u.name}.{s.name}"] = s.w
        return u, out

    def ckunit(self, i, cks, late):
        """A unit that makes clocks from the given ones: (unit, [new clocks])."""
        r, f = self.r, self.f
        u, cache, new = Unit(f"g{i}"), {}, []
        kinds = [k for k in self.KINDS if f[k]] + ["own"] * bool(self.pins)
        for k in range(r.randint(1, 2)):
            kind, a = r.choice(kinds), r.choice(cks)
            ck, en = f"ck{len(u.clocks)}", self.fit(self.port(u, r.choice(self.pins if self.pins and r.random() < 0.5 else late), cache), 1)
            u.clocks.append(a)
            if kind == "div":
                n = r.randint(0, 2)
                u.decl += [f"  reg [1:0] n{k};", f"  reg d{k};"]
                if f["free"] and r.random() < 0.7:       # (its first edge can be that of the reset's release)
                    u.body += [f"  always @({r.choice(('posedge', 'negedge', 'negedge'))} {ck})",
                               f"    begin n{k} <= n{k} + 2'd1; if (n{k} == 2'd{r.choice((0, 1, 2, 3, 3))}) d{k} <= ~d{k}; end"]
                else:
                    u.body += [f"  always @(posedge {ck} or posedge rst)", f"    if (rst) begin n{k} <= 2'd0; d{k} <= 1'b0; end",
                               f"    else if (n{k} == 2'd{n}) begin n{k} <= 2'd0; d{k} <= ~d{k}; end else n{k} <= n{k} + 2'd1;"]
                o = f"d{k}"
                if f["icg"] and r.random() < 0.5:        # a gate behind it
                    u.decl.append(f"  reg h{k};")
                    u.body.append(f"  always @* if (!d{k}) h{k} = {en};")
                    o = f"d{k} & h{k}"
            elif kind == "icg":
                u.decl.append(f"  reg h{k};")
                u.body.append(f"  always @* if (!{ck}) h{k} = {en};")
                o = f"{ck} & h{k}"
            elif kind == "and":
                o = f"{ck} {'|' if self.pins and r.random() < 0.5 else '&'} {en}"
            elif kind == "inv":
                o = f"~{ck}"
            elif kind == "org":
                u.decl.append(f"  reg h{k};")
                u.body.append(f"  always @* if ({ck}) h{k} = {en};")
                o = f"{ck} | h{k}"
            elif kind == "own":                          # a data input is a clock
                o = self.fit(self.port(u, r.choice(self.pins), cache), 1)
            else:
                b = r.choice(cks)
                u.clocks.append(b)
                o = f"{en} ? {ck} : ck{len(u.clocks) - 1}"
            u.outs.append((f"x{k}", 1, o, f"{u.name}_x{k}"))
            new.append(f"{u.name}_x{k}")
        return u, new

    def make(self):
        r, f = self.r, self.f
        n = r.randint(3, 7)
        din = [Sig("din", 32)] + ([Sig("dinb", 16)] if r.random() < 0.4 else [])
        # (the registered outputs of all units: any unit may read them, so their widths are chosen first)
        names = [f"u{i}" for i in range(n)]
        twins = {x: x + "t" for x in names if f["twin"] and r.random() < 0.4}
        late = []
        for x in names:
            w = r.choice((8, 16, 32))
            late += [Sig(y + s, v) for y in (x, twins.get(x)) if y for s, v in (("_q", w), ("_e", 1))]
        want = {s.name: s.w for s in late}
        cks, us, self.resets, self.pins = list(self.pclk), [], ["rst"], din if f["pin"] else []
        for i in range(r.randint(0, 3) if self.pins or any(f[k] for k in self.KINDS) else 0):
            g, new = self.ckunit(i, cks, late)
            us.append(g)
            cks += new
        if f["rst"]:                                     # a reset that a register makes, now and then also later on
            u, cache = Unit("h0"), {}
            u.clocks = [r.choice(cks)]
            c = " & ".join(f"({self.expr(3, [self.port(u, r.choice(late), cache)], 1)} == 3'd{r.randint(1, 7)})" for _ in range(3))
            u.decl, u.body = ["  reg [2:0] sr;"], ["  always @(posedge ck0 or posedge rst)", "    if (rst) sr <= 3'b111;",
                                                    f"    else if ({c}) sr <= 3'b111; else sr <= {{sr[1:0], 1'b0}};"]
            u.outs = [("x0", 1, "sr[2]", "h0_x0")]
            us.append(u)
            self.resets.append("h0_x0")
        if self.pins and r.random() < 0.3:
            self.resets.append(f"(din[{r.randrange(8)}] & din[{r.randrange(8, 16)}] & din[{r.randrange(16, 24)}])")
        if f["ckd"]:
            late.append(Sig(r.choice(cks), 1))
        pool = list(din) + [Sig("rst", 1)] * bool(f["srst"])
        for i, x in enumerate(names):
            u, out = self.unit(i, cks, pool, late)
            u.outs = [(p, want[s], e if w == want[s] else self.refit(e, w, want[s]), s) if s in want else (p, w, e, s) for p, w, e, s in u.outs]
            us.append(u)
            pool += out
            if x in twins:                               # (the same module with other inputs, perhaps with other clocks)
                t = u.twin(twins[x])
                t.ins = [(p, w, r.choice([s] + [q.name for q in late if q.w == w])) for p, w, s in u.ins]
                if r.random() < 0.4:
                    t.clocks = r.sample(cks, len(u.clocks))
                us.append(t)
                pool += [Sig(t.name + s.name[len(x):], s.w, i) for s in out]
                self.signals.update({t.name + k[len(x):]: w for k, w in list(self.signals.items()) if k.startswith(x + ".")})
        for i in range(r.randint(1, 3) if f["open"] else 0):
            t, out = self.latches(i, cks, late + din)
            us.append(t)
            for o in out:                                # (they read registers and inputs only: no loop, whoever reads them)
                for u in us:
                    u.ins = [(p, w, o.name if u.name[0] == "u" and w == o.w and r.random() < 0.25 else s) for p, w, s in u.ins]
        while True:                                      # (Yosys drops an instance that nothing reads)
            read = {c for u in us for c in u.clocks + [u.reset] + [s for _, _, s in u.ins]}
            keep = [u for u in us if u.name[0] in "ul" or any(s in read for _, _, _, s in u.outs)]
            if len(keep) == len(us):
                break
            us = keep
        self.units = [u.name for u in us]
        nets, tops, L = [], [], []

        def wid(w):
            return f"[{w - 1}:0] " if w > 1 else ""
        for u in us:
            if u.of == u.name:
                cp = [f"  input  wire ck{k}" for k in range(len(u.clocks))] + ["  input  wire rst"]
                L += ["", f"module {self.name}_{u.name} (", ",\n".join(cp + [f"  input  wire {wid(w)}{p}" for p, w, _ in u.ins] + [f"  output wire {wid(w)}{p}" for p, w, _, _ in u.outs]), ");"]
                L += u.decl + u.body + [f"  assign {p} = {e};" for p, _, e, _ in u.outs] + ["endmodule"]
            nets += [f"  wire {wid(w)}{s};" for _, w, _, s in u.outs]
            con = [f".ck{k}({c})" for k, c in enumerate(u.clocks)] + [f".rst({u.reset})"] + [f".{p}({s})" for p, _, s in u.ins] + [f".{p}({s})" for p, _, _, s in u.outs]
            tops.append(f"  {self.name}_{u.of} {u.name} ({', '.join(con)});")
        sig = [u.name for u in us if u.name[0] in "ul"]
        ports = [f"  input  wire {c}" for c in self.pclk] + ["  input  wire rst"] + [f"  input  wire {wid(s.w)}{s.name}" for s in din] + [f"  output wire [31:0] y{k}" for k in range(len(sig))]
        head = [f"module {self.name} (", ",\n".join(ports), ");"] + nets + tops + [f"  assign y{k} = {u}_o;" for k, u in enumerate(sig)] + ["endmodule"]
        self.text = "\n".join([f"// made by tools/fuzz.py, seed {self.name[2:]}: {' '.join(k for k, v in f.items() if v)}"] + head + L) + "\n"

    @staticmethod
    def refit(e, w, v):
        return f"{{{v - w}'h0, {e}}}" if v > w else f"({e}) & {{{w}{{1'b1}}}}"


def make(seed, a):
    """The files of a seed: the design, a cut of it, rates; run.json says how to run it. Returns their directory."""
    g = Gen(seed, a.only, a.without, a.also)
    r = random.Random(~seed)
    d = os.path.join(a.dir, str(seed))
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.join(d, "defs"))
    open(os.path.join(d, g.name + ".v"), "w").write(g.text)
    json.dump({"sources": [os.path.join(d, g.name + ".v")], "clocks": g.pclk, "reset": ["rst", 1]}, open(os.path.join(d, "defs", g.name + ".json"), "w"))
    k = len(g.units) if r.random() < (0.5 if g.f["twin"] else 0.3) else r.randint(1, min(4, len(g.units)))
    part = [r.randrange(k) for _ in g.units] if k < len(g.units) else list(range(k))
    ix = {q: i for i, q in enumerate(sorted(set(part)))}
    units = {u: ix[q] for u, q in zip(g.units, part)}
    flat = [u for u in g.units if g.f["flat"] and r.random() < 0.4]
    if len(flat) == len(units) or not set(range(len(ix))) <= {q for u, q in units.items() if u not in flat}:
        flat = []                                        # (every partition keeps an instance)
    spec = {"units": {u: q for u, q in units.items() if u not in flat}, "rates": "rates.json.gz"}
    if flat:
        spec["expand"] = {u: units[u] for u in flat}
    if g.f["rst"]:
        spec["exact_resets"] = r.random() < 0.7
    u = random.Random(f"ungated {seed}")                 # (of its own: a seed keeps its design)
    if u.random() < 0.3:                                 # partitions with and without a gate side by side
        spec["ungated"] = [p for p in range(len(ix)) if u.random() < 0.5]
    rates = {s: [r.choice((0.0, 0.001, 0.03, 0.3, 1.0))] for s in g.signals if r.random() < 0.9}
    tab, call = {"workloads": ["w"], "rates": rates}, None
    r = random.Random(f"cycles {seed}")                  # (of its own: a seed keeps its design)
    if r.random() < 0.75:                                # the cycles in which they change: some share them, most do not
        n = 64 * r.randint(1, 3)
        sets = [sum((r.random() < q) << i for i in range(n)) or 1 for q in (0.01, 0.03, 0.1, 0.3, 0.3, 0.5, 0.8)] + [(1 << n) - 1]
        tab.update(cycles=n, sets=[f"{x:x}" for x in sets],
                   changed={s: len(sets) - 1 if q[0] == 1 else r.randrange(len(sets)) for s, q in rates.items() if q[0] and r.random() < 0.9})
        call = r.choice((1, 10, None))                   # (how much a function costs, see regroup.CALL: a cheap one can be small)
    with gzip.open(os.path.join(d, "rates.json.gz"), "wt") as f:
        json.dump(tab, f)
    json.dump(spec, open(os.path.join(d, "cut.json"), "w"))
    json.dump({"design": g.name, "seed": seed, "parts": len(ix), "call": call, "features": [k for k, v in g.f.items() if v],
               "ratio": ",".join(f"{c}={v}" for c, v in g.ratio.items())}, open(os.path.join(d, "run.json"), "w"))
    return d


def again(d, modes, cycles):
    """Builds and runs the split in directory d; the result as in one()."""
    j = json.load(open(os.path.join(d, "run.json")))
    os.environ.update(HDLPDES_DEFS=os.path.join(d, "defs"), HDLPDES_GATECHECK="1", HDLPDES_NBAGATE="1")
    os.environ.setdefault("HDLPDES_CFLAGS", "-O0")
    os.environ.setdefault("HDLPDES_STALL", "20")
    if j.get("call"):
        os.environ["HDLPDES_CALL"] = str(j["call"])
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import autosplit                                     # (they read the environment)
    import gsplit
    import statecheck
    cut = os.path.join(d, "cut.json")
    spec = json.load(open(cut))

    def merged(split, what):
        "What split(cut) returns; partitions that cannot be apart become one, as in the automatic flow."
        nonlocal spec
        while True:
            try:
                return split()
            except (autosplit.Together, gsplit.Unsupported) as e:
                print(e, e.groups, flush=True)
                new, _ = autosplit.together(spec, e.groups)
                if new == spec:
                    sys.exit("refused: " + " ".join(str(e).split()) + f" ({what})")
                of = {q: i for i, q in enumerate(sorted({q for x in ("units", "glue", "expand") for q in new.get(x, {}).values()}))}
                spec = dict(new, **{x: {u: of[q] for u, q in new[x].items()} for x in ("units", "glue", "expand") if x in new})
                json.dump(spec, open(cut, "w"))
    if spec.get("expand") and "glue" not in spec:        # the registers of the flattened units: each goes somewhere
        r, sp = random.Random(j["seed"]), merged(lambda: gsplit.Split(j["design"], "inst:" + cut), "before any register was assigned")
        k, some = max(spec["units"].values()) + 1, r.choice((0.1, 0.5, 1.0))
        spec["glue"] = {c: r.randrange(k) if r.random() < some else q for c, q in sorted(sp.glue_seq.items())}
        json.dump(spec, open(cut, "w"))
    sp = merged(lambda: autosplit.analyse(j["design"], cut, False), "inside one partition")
    print(sp.describe(), flush=True)
    for m in modes:
        os.environ["HDLPDES_NBAGATE"] = m
        print(f"gate {m}:", flush=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            same = gsplit.xcheck(sp, cycles, 1, j["ratio"], [1])
        print(out.getvalue(), flush=True)
        if not same and sp.laxreset:
            sys.exit("refused: resets in mid-run, without exact_resets")
        if not same or statecheck.compare(sp, cycles, 1, j["ratio"], 1) not in ([], ["(nothing compared)"]):
            # (what a latch holds that the reset closes at the very start: see Split._latch_inputs)
            sys.exit("refused: the reset at time 0 closes a latch" if "the reset at time 0" in out.getvalue() else f"gate {m}: wrong")
    print("EQUAL", sp.k)


def auto(d, j, cycles):
    """The command that partitions the design in directory d automatically."""
    return [sys.executable, os.path.join(ROOT, "tools", "autosplit.py"), "run", j["design"], "--window", f"100:{cycles}", "--clock-ratio", j["ratio"],
            "--parts", str(2 + j["seed"] % 3), "--rounds", "1", "--effort", "4", "--top", "1", "--reps", "1", "--windows", "4", "--threads", "1"]


def one(seed, a):
    """(seed, "EQUAL k" (partitions in the end), "refused: why" or what went wrong, number of partitions in the cut, features)"""
    d = make(seed, a)
    j = json.load(open(os.path.join(d, "run.json")))
    cmd, env = [sys.executable, os.path.abspath(__file__), "--again", d, "--modes", ",".join(a.modes), "--cycles", str(a.cycles)], dict(os.environ)
    if a.auto:
        cmd = auto(d, j, a.cycles)
        env.update({"HDLPDES_DEFS": os.path.join(d, "defs"), "HDLPDES_CFLAGS": "-O0", "HDLPDES_STALL": "20", "HDLPDES_CALL": str(j["call"] or "")})
        env = {k: v for k, v in env.items() if v or k != "HDLPDES_CALL"}
        print(" ".join([f"{k}={env[k]}" for k in ("HDLPDES_DEFS", "HDLPDES_CFLAGS", "HDLPDES_CALL") if k in env] + cmd), file=open(os.path.join(d, "cmd"), "w"))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, env=env)
        out = p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        p, out = None, "no end"
    lines = out.splitlines() or [""]
    last = lines[-1]
    what = last if p and not p.returncode and last.startswith("EQUAL ") else last[:250] if last.startswith("refused: ") else ""
    if a.auto and p and not p.returncode and any("monolithic" in x and "MATCH" in x and "MISMATCH" not in x for x in lines) and any("all equal" in x for x in lines):
        what = "EQUAL " + (re.findall(r"unit-level split of (\d+) partitions", out) or ["?"])[-1]
    elif a.auto and p and (last.endswith("(inside one unit)") or "after the reset at time 0" in last):
        what = f"refused: {last}"[:250]
    if not what:
        why = [ln for ln in lines if re.search(r"mismatch|DIFFER|differ|publish|should be|rror|failed|waits|wrong|not match", ln)] or lines[-1:]
        what = " | ".join(x[-200:] for x in why[:3])
    if what.startswith(("EQUAL", "refused")) and not a.keep:
        for x in (d, *(os.path.join(ROOT, "build", x, j["design"]) for x in ("gsplit", "rtl"))):
            shutil.rmtree(x, ignore_errors=True)
        for x, y in (("verilator", "_t"), ("auto", "_v"), ("auto", "")):
            for z in os.listdir(os.path.join(ROOT, "build", x)) if os.path.isdir(os.path.join(ROOT, "build", x)) else ():
                if z.startswith(j["design"] + y) and (y or z == j["design"]):
                    shutil.rmtree(os.path.join(ROOT, "build", x, z), ignore_errors=True)
    else:
        open(os.path.join(d, "log.txt"), "w").write(out)
    return seed, what, j["parts"], j["features"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("seeds", nargs="*", default=["1:20"])
    ap.add_argument("--cycles", type=int, default=1500)
    ap.add_argument("--jobs", type=int, default=len(os.sched_getaffinity(0)))
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--modes", default="0,1,3,5")
    ap.add_argument("--only", default="")
    ap.add_argument("--without", default="")
    ap.add_argument("--with", dest="also", default="")
    ap.add_argument("--dir", default=os.path.join(ROOT, "build", "fuzz"))
    ap.add_argument("--again")
    ap.add_argument("--auto", action="store_true")
    a = ap.parse_args()
    a.modes = a.modes.split(",")
    if a.again:
        return again(a.again, a.modes, a.cycles)
    a.only, a.without, a.also = ([x for x in v.split(",") if x] for v in (a.only, a.without, a.also))
    seeds = [s for x in a.seeds for s in (range(int(x.split(":")[0]), int(x.split(":")[1]) + 1) if ":" in x else [int(x)])]
    n = collections.Counter()
    with concurrent.futures.ThreadPoolExecutor(a.jobs) as ex:
        for f in concurrent.futures.as_completed([ex.submit(one, s, a) for s in seeds]):
            s, what, k, feats = f.result()
            kind = what.split()[0].rstrip(":") if what.startswith(("EQUAL", "refused")) else "FAIL"
            n[kind] += 1
            print(f"{kind} {s} ({k} parts; {' '.join(feats)}): "
                  + (f"{what.split()[1]} {'units' if a.auto else 'partition(s)'} after merging" if kind == "EQUAL" else what)
                  + (f"\n     {'command in' if a.auto else sys.argv[0] + ' --again'} {os.path.join(a.dir, str(s), 'cmd' if a.auto else '')}" if kind == "FAIL" else ""), flush=True)
    print(f"{len(seeds)} designs: {n['EQUAL']} equal, {n['refused']} refused, {n['FAIL']} wrong")
    sys.exit(bool(n["FAIL"]))


if __name__ == "__main__":
    main()
