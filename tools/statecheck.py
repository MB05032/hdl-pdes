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
import gsplit
import verilator_ref as vr

MEMBER = re.compile(r"^\s*(?:alignas\([\w:]+\)\s*)?(?:::)?(?:CData|SData|IData|QData|VlWide<\d+>|VlUnpacked<[^;]*>)\s*(?:/\*[^*]*\*/\s*)?(\w+);", re.M)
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


def nice(x):
    """Verilator's name of a signal as it is written in Verilog."""
    x = re.sub(r"\b__PVT__", "", x).replace("__DOT__", ".").replace("__BRA__", "[").replace("__KET__", "]")
    return re.sub(r"__0([0-9A-F]{2})", lambda m: chr(int(m[1], 16)), x)


class Registers:
    """What the design keeps from one clock edge to the next: its flip-flops and memories, by instance path and signal."""

    def __init__(self, design):
        tree, local, self.bits, self.total = costs.Tree(design), {}, {}, 0
        for m in set(tree.mod.values()):
            q, mem = set(), {}
            for c in tree.H[m]["cells"].values():
                if c["type"] == "$mem_v2":
                    x = c["parameters"]
                    mem[x["MEMID"].lstrip("\\")] = int(x["SIZE"], 2) * int(x["WIDTH"], 2)
                elif c["type"] in gsplit.SEQ_TYPES and "latch" not in c["type"]:   # (a latch follows its input, which may be put off)
                    q.update(x for x in c["connections"]["Q"] if isinstance(x, int))
            nets, arr = {}, collections.defaultdict(list)
            for nm, n in tree.H[m]["netnames"].items():
                if not n.get("hide_name"):
                    b = [None if x in ("0", "1", "x", "z") else x if x in q else -1 for x in n["bits"]]   # (-1: no register)
                    nets[nm] = [None] * n.get("offset", 0) + (b[::-1] if n.get("upto") else b)
                    if x := re.fullmatch(r"(.+)\[\d+\]", nm):
                        arr[x[1]].append(b)
            for nm, bs in arr.items():           # (an array that Verilator keeps in one piece)
                nets.setdefault(nm, [x for b in bs for x in b])
            nets = {nm: b for nm, b in nets.items() if any(x is not None and x >= 0 for x in b)}
            local[m] = nets, mem, len(q) + sum(mem.values())
        for P, m in tree.mod.items():
            nets, mem, n = local[m]
            self.total += n
            pre = P + "." if P else ""
            self.bits.update((pre + nm, (P, b)) for nm, b in nets.items())
            self.bits.update((pre + nm, (P, n)) for nm, n in mem.items())

    def of(self, x):
        """The register bits that a signal holds, or a part of one (x[7:0]): (instance, net bits), for a memory (instance, its
        size); None if it is not made of registers alone."""
        m = None if x in self.bits else re.fullmatch(r"(.+)\[(\d+):(\d+)\]", x)
        P, b = self.bits.get(m[1] if m else x, (None, None))
        if isinstance(b, list):
            b = [y for y in (b[int(m[3]):int(m[2]) + 1] if m else b) if y is not None]
            return (P, b) if b and min(b) >= 0 else None
        return None if b is None or m else (P, b)

    def covered(self, names):
        """How many register bits these signals hold."""
        c = collections.defaultdict(set)
        for x in names:
            P, b = self.of(x)
            c[P].update(b if isinstance(b, list) else [(x, i) for i in range(b)])
        return sum(map(len, c.values()))


def table(md, top, fn, want):
    """Writes the C++ source of `void FN(const void* root, FILE*)` for the Verilated model in the directory md, which prints
    the variables that `want` (a function of a member's path) says. Returns (file, their paths)."""
    cls = {os.path.basename(h)[:-2]: open(h).read() for h in glob.glob(os.path.join(md, f"V{top}_*.h"))}
    cls = {c: re.split(r"^\};", t, maxsplit=1, flags=re.M)[0] for c, t in cls.items() if re.search(r"^(?:class|struct)\b.*\b" + c + r"\b.*\{", t, re.M)}
    root = f"V{top}___024root"
    names, body, tabs = [], [], []

    def walk(c, expr, pre):
        vs = [x for x in dict.fromkeys(MEMBER.findall(cls[c])) if want(pre + x)]
        if vs:
            tabs.append(f"static const Var v{len(tabs)}[] = {{" + ", ".join(f"{{offsetof({c}, {x}), sizeof({c}::{x})}}" for x in vs) + "};")
            body.append(f"  put(f, {len(names)}, v{len(tabs) - 1}, {len(vs)}, {expr});")
            names.extend(pre + x for x in vs)
        for sub, x in CHILD.findall(cls[c]):     # (modules that Verilator did not inline)
            if sub in cls and sub != root and not sub.endswith("__Syms"):
                walk(sub, f"({expr})->{x}", pre + x + "__DOT__")
    walk(root, "r", "")
    f = os.path.join(md, "state.cpp")
    s = ("#include <cstddef>\n#include <cstdio>\n" + "".join(f'#include "{c}.h"\n' for c in sorted(cls)) + TABLE + "\n".join(tabs) +
         f"\nvoid {fn}(const void* v, FILE* f) {{\n  const {root}* const r = (const {root}*)v; (void)r;\n" + "\n".join(body) + "\n}\n")
    if not os.path.exists(f) or open(f).read() != s:
        open(f, "w").write(s)
    return f, names


def link(out, main, tables, dirs, libs):
    """Links a simulator with tables, if one of its parts is new."""
    if gsplit.fresh(out, [main] + tables + libs):
        return
    inc = [x for d in dirs + [gsplit.VINC, os.path.join(gsplit.VINC, "vltstd")] for x in ("-I", d)]
    objs = []
    for f in tables:
        objs.append(f[:-4] + ".o")
        gsplit.sh(["g++", "-std=c++20", "-O0", "-w", "-I", os.path.dirname(f), "-c", f, "-o", objs[-1]] + inc)
    gsplit.sh(["g++", "-std=c++20", "-O2", "-w", "-march=native", "-pthread", "-DHDLPDES_STATE", main, "-o", out] + inc + objs + libs + ["-latomic"])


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


def kept(verilog, mn):
    """Whether a member of a partition's model has the value of the signal it is named after. The module of the partition itself comes
    from Yosys (the instances in it are the design's own source): a register that the design assigns in parts is several
    registers there, and Verilator keeps the net that joins them only as far as something reads it. So of that module only
    registers and inputs count."""
    own = set(re.findall(r"^  (?:reg|input) (?:\[\d+:\d+\] )?(\w+)\b", open(verilog).read(), re.M))

    def f(x):
        x = x.split(mn + "__DOT__")[-1]
        return "__DOT__" in x or x in own
    return f


def compare(sp, cycles, seed, ratios, threads):
    """The registers of split sp and of monolithic Verilator after so many cycles. Prints the result, returns the names that differ."""
    regs, d = Registers(sp.design), os.path.dirname(vr.build(sp.design, 1))
    ra = list(vr.ratio_args(sp.design, ratios))
    top = sp.design + "."

    def of(x):                                   # (monolithic model: its top module is part of the names)
        x = nice(x)
        return x[len(top):] if x.startswith(top) else x
    f, names = table(d, sp.design, "hdlpdes_state", lambda x: regs.of(of(x)))
    exe = os.path.join(d, "Vstate")
    link(exe, os.path.join(d, "tb.cpp"), [f], [d], [os.path.join(d, f"V{sp.design}__ALL.a")] + [os.path.join(d, x) for x in ("verilated.o", "verilated_threads.o") if os.path.exists(os.path.join(d, x))])
    ref = dict(zip(map(of, names), dump([exe, str(cycles), str(seed), "-"] + ra, os.path.join(d, "state.txt"))[0]))

    ident = {p: sp.signal_names(p) for p in range(sp.k)}
    clean = {p: (lambda x, f=ident[p]: nice(f(x) or "")) for p in range(sp.k)}
    tabs, var = [], {}
    for mn in dict.fromkeys(sp.cls.values()):
        ps = [p for p in range(sp.k) if sp.cls[p] == mn]
        real = kept(os.path.join(sp.dir, mn + ".v"), mn)
        f, var[mn] = table(os.path.join(sp.dir, f"obj_{mn}"), mn, f"V{mn}_state", lambda x: real(x) and any(regs.of(clean[p](x)) for p in ps))
        tabs.append(f)
    dirs = [os.path.join(sp.dir, f"obj_{mn}") for mn in var]
    exe = os.path.join(sp.dir, "Vstate")
    link(exe, os.path.join(sp.dir, "runtime.cpp"), tabs, dirs, [os.path.join(sp.dir, f"obj_{mn}", f"V{mn}__ALL.a") for mn in var] +
         [os.path.join(sp.dir, "vlrt", x) for x in ("verilated.o", "verilated_threads.o")])
    got = collections.defaultdict(set)           # (a register that several partitions have a copy of: all of them)
    for p, vals in enumerate(dump([exe, str(cycles), str(seed), "-", str(threads)] + ra, os.path.join(sp.dir, "state.txt"))):
        for x, v in zip(var[sp.cls[p]], vals):
            if regs.of(clean[p](x)):
                got[clean[p](x)].add(v)
    both = [x for x in ref if x in got]
    bad = sorted(x for x in both if got[x] != {ref[x]})
    print(f"{sp.design} [{os.path.basename(sp.dir)}]: after {cycles} cycles {len(both):,} registers and memories compared by name, "
          + ("all equal" if not bad else f"{len(bad)} DIFFER: " + ", ".join(f"{x} ({' / '.join(v.split()[1] for v in sorted(got[x]))} instead of {ref[x].split()[1]})" for x in bad[:8]))
          + f"; they hold {100 * regs.covered(both) / max(1, regs.total):.1f}% of the design's {regs.total:,} bits of state", flush=True)
    return bad
