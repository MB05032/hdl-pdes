"""The registers of a split against those of monolithic Verilator, by hierarchical name, at the end of a run (`gsplit.py xcheck
--state`). The primary outputs of a chip show little of what goes on inside; a register that went astray shows here.

What is a register says the elaborated design: a net whose bits all come from flip-flops, or a memory. Both simulators are
linked once more with a table of the variables of these names (the models themselves stay as they are), and the test bench
and the runtime, compiled with HDLPDES_STATE, write their values to the file $HDLPDES_STATE when a run ends."""
import collections
import glob
import os
import re
import subprocess

import costs
import cut
import gsplit
import verilator_ref as vr

# (of the ports the outputs: at the end of a run the inputs of a partition may wait for the last messages)
MEMBER = re.compile(r"^\s*(?:alignas\([\w:]+\)\s*)?(?:(?:::)?(?:CData|SData|IData|QData|VlWide<\d+>|VlUnpacked<[^;]*>)\s*(?:/\*[^*]*\*/\s*)?|VL_OUT\w*\()(\w+)[;,]", re.M)
SLICE = re.compile(r"(.+)\[(\d+):(\d+)\]")
CHILD = re.compile(r"^\s*(V\w+)\*\s+(?:const\s+)?(\w+);", re.M)
TABLE = r"""struct Var { unsigned o, s; };
// a line per variable: its number, its size, its value (or a hash of it, above 64 bytes)
static void put(FILE* f, int i, const Var* v, unsigned n, const void* base) {
  for (unsigned k = 0; k < n; k++) {
    const unsigned char* const b = (const unsigned char*)base + v[k].o;
    fprintf(f, "%u %u ", i + k, v[k].s);
    if (v[k].s <= 64) for (unsigned j = v[k].s; j--;) fprintf(f, "%02x", b[j]);
    else { unsigned long long h = 1469598103934665603ull; for (unsigned j = 0; j < v[k].s; j++) h = (h ^ b[j]) * 1099511628211ull; fprintf(f, "#%016llx", h); }
    fputc('\n', f); } }
"""


def members(text):
    """The variables that a class of a Verilated model declares: {name: how to get at it}. (Newer versions put the ports of a
    design into a struct with a name.)"""
    named = [(m.start(1), m.end(1), m[2] + ".") for m in re.finditer(r"struct \{([^{}]*)\}\s*(\w+);", text)]
    return {m[1]: next((n for a, b, n in named if a <= m.start() < b), "") + m[1] for m in MEMBER.finditer(text)}


def nice(x):
    """Verilator's name of a signal as it is written in Verilog."""
    x = re.sub(r"\b__PVT__", "", x).replace("__DOT__", ".").replace("__BRA__", "[").replace("__KET__", "]")
    return re.sub(r"__0([0-9A-Fa-f]{2})", lambda m: chr(int(m[1], 16)), x)


class Registers:
    """What the design keeps from one clock edge to the next: its flip-flops and memories. A bit of a flip-flop is (instance path,
    net in its module)."""

    def __init__(self, design):
        tree = costs.Tree(design)
        self.mod, self.local, self.total, self.memo = tree.mod, {}, 0, {}
        for m in set(tree.mod.values()):
            q, mem, drv = set(), {}, {}
            for cn, c in tree.H[m]["cells"].items():
                if c["type"] == "$mem_v2":
                    x = c["parameters"]
                    mem[x["MEMID"].lstrip("\\")] = int(x["SIZE"], 2) * int(x["WIDTH"], 2)
                elif c["type"] in gsplit.SEQ_TYPES and "latch" not in c["type"]:   # (a latch follows its input, which may be put off)
                    q.update(x for x in c["connections"]["Q"] if isinstance(x, int))
                elif c["type"] in tree.H:
                    sub = tree.H[c["type"]]["ports"]
                    drv.update((x, (cn, sub[p]["bits"][i])) for p, v in c["connections"].items() if sub[p]["direction"] == "output"
                               for i, x in enumerate(v) if isinstance(x, int) and i < len(sub[p]["bits"]))
            nets, arr = {}, collections.defaultdict(dict)
            for nm, n in tree.H[m]["netnames"].items():
                if not n.get("hide_name"):
                    nets[nm] = n["bits"], n.get("offset", 0), n.get("upto")
                    if x := re.fullmatch(r"(.+)\[(\d+)\]", nm):
                        arr[x[1]][int(x[2])] = n["bits"]
            for nm, bs in arr.items():           # (an array that Verilator keeps in one piece: elements of 8, 16, 32, 64, 96... bits)
                w = max(map(len, bs.values()))
                w = next((s for s in (8, 16, 32, 64) if w <= s), -(-w // 32) * 32)
                nets.setdefault(nm, ([x for i in sorted(bs) for x in bs[i] + ["0"] * (w - len(bs[i]))], 0, True))
            self.local[m] = nets, mem, q, drv, {tuple(b) for b, *_ in nets.values() if q.issuperset(x for x in b if isinstance(x, int))}
        for m in tree.mod.values():
            self.total += len(self.local[m][2]) + sum(self.local[m][1].values())

    def _find(self, x, what):
        "The instance and the entry in one of its tables of a name."
        i = len(x)
        while i >= 0:                            # (names may have dots of their own)
            i = x.rfind(".", 0, i)
            P, nm = (x[:i], x[i + 1:]) if i >= 0 else ("", x)
            if P in self.mod and nm in self.local[self.mod[P]][what]:
                return P, self.local[self.mod[P]][what][nm]
        return None

    def memory(self, x):
        "The size of the memory x in bits, or None."
        at = self._find(x, 1)
        return at and at[1]

    def place(self, x):
        "(instance, name) of the memory x."
        P = self._find(x, 1)[0]
        return P, x[len(P) + bool(P):]

    def of(self, x, full=False):
        """The flip-flops that the signal x holds, or a part of one (x[7:0]), from its lowest bit on (None: a constant). None if it
        is not made of flip-flops alone, or if the simulator may not keep all of it: a net that joins several registers has
        only the bits that something reads. full: this one is complete (a port)."""
        if (x, full) not in self.memo:
            m = None if self._find(x, 0) else SLICE.fullmatch(x)
            at = self._find(m[1] if m else x, 0)
            out = None
            if at and not (m and at[1][2]):
                P, (bits, off, _) = at
                if m:
                    bits = bits[int(m[3]) - off:int(m[2]) + 1 - off]
                out = [self._driver(P, y) for y in bits]
                Q = {o[0] for o in out if o}
                if 0 in out or not Q or not (full or P in Q and len(Q) == 1 or
                                             len(Q) == 1 and tuple(o and o[1] for o in out) in self.local[self.mod[min(Q)]][4]):
                    out = None
            self.memo[x, full] = out
        return self.memo[x, full]

    def _driver(self, P, y):
        "The flip-flop that a net comes from: (instance, net), None for a constant, 0 if it is something else."
        while isinstance(y, int):
            _, _, q, drv, _ = self.local[self.mod[P]]
            if y in q:
                return P, y
            if y not in drv:
                return 0
            cn, y = drv[y]
            P = f"{P}.{cn}" if P else cn
        return None


def table(md, top, fn, want, f=None):
    """Writes the C++ source of `void FN(const void* root, FILE*)` for the Verilated model in the directory md, which prints
    the variables that `want` (a function of a member's path) says. Returns (file, their paths)."""
    cls = {}
    for h in glob.glob(os.path.join(md, f"V{top}_*.h")):   # (other structs may precede the class of a file)
        c = os.path.basename(h)[:-2]
        if m := re.search(r"^(?:class|struct)\b[^;{]*\b" + c + r"\b[^;{]*\{.*?^\};", open(h).read(), re.M | re.S):
            cls[c] = m[0]
    root = f"V{top}___024root"
    names, body, tabs = [], [], []

    def walk(c, expr, pre):
        at = members(cls[c])
        vs = [x for x in at if want(pre + x)]
        if vs:
            tabs.append(f"static const Var v{len(tabs)}[] = {{" + ", ".join(f"{{offsetof({c}, {at[x]}), sizeof((({c}*)0)->{at[x]})}}" for x in vs) + "};")
            body.append(f"  put(f, {len(names)}, v{len(tabs) - 1}, {len(vs)}, {expr});")
            names.extend(pre + x for x in vs)
        for sub, x in CHILD.findall(cls[c]):     # (modules that Verilator did not inline)
            if sub in cls and sub != root and not sub.endswith("__Syms"):
                walk(sub, f"({expr})->{x}", pre + x + "__DOT__")
    walk(root, "r", "")
    f = f or os.path.join(md, "state.cpp")
    s = ("#include <cstddef>\n#include <cstdio>\n" + "".join(f'#include "{c}.h"\n' for c in sorted(cls)) + TABLE + "\n".join(tabs) +
         f"\nvoid {fn}(const void* v, FILE* f) {{\n  const {root}* const r = (const {root}*)v; (void)r;\n" + "\n".join(body) + "\n}\n")
    if not os.path.exists(f) or open(f).read() != s:
        open(f, "w").write(s)
    return f, names


def link(out, main, tables, dirs, libs):
    """Links a simulator with tables, if one of its parts is new."""
    if gsplit.fresh(out, [main] + tables + libs):
        return
    inc = [x for d in dirs for x in ("-I", d)]
    objs = []
    for f, lib in zip(tables, libs):             # (each belongs to a model: its headers are as old as its library)
        objs.append(f[:-4] + ".o")
        if not gsplit.fresh(objs[-1], [f, lib]):
            gsplit.sh(["g++", *gsplit.library("-O0")[0], "-w", "-I", os.path.dirname(f), "-c", f, "-o", objs[-1]] + inc)
    flags, vobjs = gsplit.library(vr.CFLAGS)
    gsplit.sh(["g++", *flags, "-w", "-DHDLPDES_STATE", main, "-o", out + ".new"] + inc + objs + libs + vobjs + ["-latomic"])
    os.replace(out + ".new", out)


def unread(sp, bad):
    """Those of the registers bad, {name: [(instance, net or name of a memory)]}, that nothing in their unit reads, over any number of others. What
    they would get from other partitions is not sent (cut.unread)."""
    tree, dead, cell, units = costs.Tree(sp.design), {}, {}, getattr(sp, "unit_part", None) or ()

    def idle(P, y):
        m, u = tree.mod[P], next((P[:i] for i in [*(i for i, x in enumerate(P) if x == "."), len(P)] if P[:i] in units), "")
        if m not in cell:
            cell[m] = {c["parameters"]["MEMID"].lstrip("\\"): cn for cn, c in tree.H[m]["cells"].items() if c["type"] == "$mem_v2"}
            cell[m].update((x, cn) for cn, c in tree.H[m]["cells"].items() if c["type"] in gsplit.SEQ_TYPES for x in c["connections"].get("Q", ()))
        if u not in dead:
            dead[u] = cut.idle(tree.H, tree.mod, u)
        return dead[u](P, cell[m][y])
    return {x for x, v in bad.items() if all(idle(P, y) for P, y in v)}


def dump(cmd, path):
    """Runs a simulator; the values it writes at the end: per model a list."""
    subprocess.run(cmd, check=True, capture_output=True, env=dict(os.environ, HDLPDES_STATE=path))
    out = []
    for ln in open(path):
        if ln[0] == "=":                         # (a partition begins)
            out.append([])
        else:
            out[-1].append(ln.split(" ", 1)[1].strip())
    os.remove(path)
    return out


def compare(sp, cycles, seed, ratios, threads):
    """The registers of split sp (of the partitions that it simulates: see boundary.py) against those of monolithic Verilator after so
    many cycles, bit by bit. Prints the result, returns the names that differ."""
    regs, d = Registers(sp.design), os.path.dirname(vr.build(sp.design, 1))
    ra = list(vr.ratio_args(sp.design, ratios))
    top = sp.design + "."

    def of(x):                                   # (monolithic model: its top module is part of the names)
        x = nice(x)
        return x[len(top):] if x.startswith(top) else x
    f, names = table(d, sp.design, "hdlpdes_state", lambda x: regs.memory(of(x)) or regs.of(of(x), "__DOT__" not in x))
    exe = os.path.join(d, "Vstate")
    link(exe, os.path.join(d, "tb.cpp"), [f], [d], [os.path.join(d, f"V{sp.design}__ALL.a")])
    ref, bit = dict(zip(map(of, names), dump([exe, str(cycles), str(seed), "-"] + ra, os.path.join(d, "state.txt"))[0])), {}
    for x, v in ref.items():
        if "#" not in v and not regs.memory(x):
            n = int(v.split()[1], 16)
            bit.update((b, n >> i & 1) for i, b in enumerate(regs.of(x) or regs.of(x, True)) if b)

    here = [p for p in range(sp.k) if p not in sp.played]
    ident = {p: sp.signal_names(p) for p in here}

    def own(p, x):                               # (a member of the partition's module itself, not of an instance in it)
        return "__DOT__" not in x.split(sp.cls[p] + "__DOT__", 1)[-1]

    def clean(p, x):                             # (what has no other name: a memory of a flattened block, which kept its own)
        return nice(ident[p](x) or ("" if re.search(r"(^|__DOT__)(n|bp)\d+$", x) else x.split(sp.cls[p] + "__DOT__", 1)[-1]))
    tabs, var = [], {}
    for mn in dict.fromkeys(sp.cls[p] for p in here):
        ps = [p for p in here if sp.cls[p] == mn]
        # The module of the partition itself comes from Yosys (the instances in it are the design's own source): a register that
        # the design assigns in parts is several registers there, and Verilator keeps the net that joins them only as far as
        # something reads it. So of that module only registers, memories and outputs count
        real = set(re.findall(r"^  (?:reg|output) (?:\[\d+:\d+\] )?\\?(\S+?)[ ;]", open(next(x for x in (os.path.join(sp.dir, f"obj_{mn}", mn + ".v"), os.path.join(sp.dir, mn + ".v")) if os.path.exists(x))).read(), re.M))
        f, var[mn] = table(os.path.join(sp.dir, f"obj_{mn}"), mn, f"V{mn}_state", lambda x: any(
            (nice(x.split(mn + "__DOT__")[-1]) in real or not own(p, x)) and (regs.memory(clean(p, x)) or regs.of(clean(p, x), own(p, x))) for p in ps),
                           os.path.join(sp.dir, f"state_{mn}.cpp"))
        tabs.append(f)
    dirs = [os.path.join(sp.dir, f"obj_{mn}") for mn in var]
    exe = os.path.join(sp.dir, "Vstate")
    link(exe, os.path.join(sp.dir, "runtime.cpp"), tabs, dirs, [os.path.join(sp.dir, f"obj_{mn}", f"V{mn}__ALL.a") for mn in var])
    seen, names, more, bad, where = set(), set(), 0, {}, {}
    for p, vals in enumerate(dump([exe, str(cycles), str(seed), "-", str(threads)] + ra, os.path.join(sp.dir, "state.txt"))):
        for x, v in zip(var[sp.cls[p]] if p in ident else (), vals):
            nm = clean(p, x)
            bs, size = regs.of(nm, own(p, x)), regs.memory(nm)
            if size or bs and "#" in v:          # (by its name: a memory, or a long array)
                if nm in ref:
                    more += (size or sum(b is not None for b in bs)) * (nm not in names)
                    names.add(nm)
                    if v != ref[nm]:
                        bad.setdefault(nm, (v, ref[nm]))
                        where.setdefault(nm, []).extend([regs.place(nm)] if size else [b for b in bs if b])
            elif bs and any(b in bit for b in bs):
                n = int(v.split()[1], 16)
                seen.update(b for b in bs if b in bit)
                names.add(nm)
                if wrong := [b for i, b in enumerate(bs) if bit.get(b, n >> i & 1) != n >> i & 1]:
                    bad.setdefault(nm, (v, f"0 {sum(bit.get(b, 0) << i for i, b in enumerate(bs)):x}"))
                    where.setdefault(nm, []).extend(wrong)
    free = unread(sp, where) if bad else ()
    bad = {x: v for x, v in bad.items() if x not in free}
    print(f"{sp.design} [{os.path.basename(sp.dir)}]: after {cycles} cycles {len(names):,} registers and memories compared, "
          + ("all equal" if not bad else f"{len(bad)} DIFFER: " + ", ".join(f"{x} ({v.split()[1]} instead of {r.split()[1]})" for x, (v, r) in sorted(bad.items())[:8]))
          + f" (and {len(free)} that nobody reads, which are not: {', '.join(sorted(free)[:3])})" * bool(free)
          + f"; they hold {100 * (len(seen) + more) / max(1, regs.total):.1f}% of the design's {regs.total:,} bits of state", flush=True)
    if regs.total and not names:                 # (a model that this file does not understand is no agreement)
        return ["(nothing compared)"]
    return sorted(bad)
