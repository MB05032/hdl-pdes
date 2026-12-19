#!/usr/bin/env python3
"""Change-gated evaluation of a Verilator 5 model (post-processes the generated C++).

Verilator runs every logic function of a region (ico, act, nba) whose triggers fired,
whether or not anything it reads changed. On OpenTitan Earl Grey about 0.2% of the state
words change per cycle, so most of those runs recompute what is already there. This
rewrite makes a function run only when it might change something:

  * A generated logic function is a pure function of the root members it reads before
    writing them (its upward-exposed reads, from a statement-level analysis of its body).
    If none of them changed since it last ran, and no other function overwrote what it
    writes, running it again would write the values already there, so it is skipped.
  * To know what changed, every run saves the members the function writes, calls it, and
    compares. A changed member marks its readers (logic functions and act-trigger groups)
    and its other writers dirty. Input ports are compared with a copy taken at the
    previous eval. Memories over BIGMEM bytes are not compared: their write statements set
    a flag instead.
  * The tracked members are laid out by writer: members with the same set of writing
    functions are contiguous and 8-byte aligned, input ports first. A function's outputs
    are then a few runs of memory, saved and compared in 32-byte blocks.
  * The act and nba regions are scanned through a dirty bitmap in Verilator's call order;
    a dirty function runs if one of its triggers fired (the guard of its call). Act
    triggers are evaluated per group (the triggers that share previous-value variables),
    only for groups whose watched values changed; the others are false, since their
    previous values equal the current ones.

Exactness: a skipped function's inputs equal those of its last run and its outputs hold
what that run wrote, so running it would change nothing. A function that calls anything
not known to be pure (system tasks, DPI, time, random) runs whenever triggered; one that
reads a member written outside the gated functions likewise. Act-trigger groups watching
input ports run on every eval (the runtime updates clock previous values directly when it
skips a falling-edge eval). Code that is not recognised leaves the model unchanged.

Verilator versions: 5.032 (the evaluation loop is generated: `eval` is wrapped) and
5.050 and later (the loop is in the runtime library: the gate is entered from
eval_sample and the eval_body__{ico,act,nba} region functions; the ports, which these
versions put in a struct __VprimaryPorts, are made plain root members; the act triggers
are not gated; the model must be verilated with -fno-inline-cfuncs, which gsplit.py adds).

All gate state (dirty bits, the port copy, memory flags) is in the root object, so a
checkpoint (memcpy of the root) carries it, and partitions sharing a class keep their own.
The original evaluation code stays: `__VgOn` (default 1) selects the gated path per
instance, and switching it on marks everything dirty.

  tools/nbagate.py OBJ_DIR [--dry]     transform a Verilator --Mdir, or report only
"""
import bisect
import collections
import glob
import os
import re
import sys

import verilator_ref  # noqa: E402
VINC = verilator_ref.vinfo()[1]
MARK = "// hdlpdes nbagate"
BIGMEM = 2048                    # members larger than this (bytes) are memories: writes set a flag
MAXSTACK = 1 << 18               # largest saved write set of one function (bytes)
MEMB = re.compile(r"vlSelfRef\.(\w+)")
MEMI = re.compile(r"vlSelfRef\.(\w+)(\[(?:0x)?[0-9a-fA-F]+U?\])?")
# macros known to write every word of their output argument (the others: partial writes)
FULL = re.compile(r"VL_(?:ZERO_W|ASSIGN_W|ADD_W|SUB_W|MUL_W|MULS_WWW|(?:CONCAT|SHIFTL|SHIFTR|SHIFTRS|SEL|COND|EXTEND|"
                  r"EXTENDS)_W\w*)$")
IMPURE = re.compile(r"VL_(?:RAND|RANDOM|URANDOM|SCOPED_RAND|TIME|WRITE|FWRITE|PRINTF|FINISH|STOP|FATAL|FOPEN|FCLOSE|"
                    r"FFLUSH|FGET|FREAD|FSCANF|SSCANF|SFORMAT|SWRITE|READMEM|WRITEMEM|VALUEPLUSARGS|TESTPLUSARGS|"
                    r"SYSTEM|FEOF|FERROR|FSEEK|FTELL|REWIND|FUNGETC|DBG|DEBUG|STACKCHECK|PROFEXEC|TRACE|PRINT)")
CALLOK = {"if", "while", "for", "sizeof", "return"}
ASSIGN = re.compile(r"(vlSelfRef\.\w++|(?<![\w.>])[A-Za-z_]\w*+)(?:\[[^\]]*\])*\s*(?:[-+*/%|&^]|<<|>>)?=(?!=)")
DECL = re.compile(r"(?:CData|SData|IData|QData|EData|VlWide<\d+>|VlUnpacked<.*>|double|float)"
                  r"\s*(?:/\*[^*]*\*/)?\s*(\w+)", re.S)
IFP = re.compile(r"if\s*\(")
DOP = re.compile(r"\s*(do|struct)\b")
ELSEP = re.compile(r"\s*else\b\s*")


def _verilated_outputs():
    """VL_ helper name -> argument positions it writes through (functions: non-const
    references and WDataOutP; #define macros: an `owp` argument). Names not found are
    unknown and treated as impure."""
    out = {}
    for f in ("verilated_funcs.h", "verilated.h", "verilated_types.h", "verilatedos.h"):
        p = os.path.join(VINC, f)
        h = open(p).read() if os.path.exists(p) else ""
        for m in re.finditer(r"\b(VL_\w+)\(((?:[^()]|\([^()]*\))*)\)\s*(?:VL_\w+\s*)*\{", h):
            ps = [x.strip() for x in m.group(2).split(",")] if m.group(2).strip() else []
            out.setdefault(m.group(1), set()).update(
                i for i, x in enumerate(ps) if "WDataOutP" in x or ("&" in x and "const" not in x))
        for m in re.finditer(r"#\s*define\s+(VL_\w+)\(([^)]*)\)", h):
            ps = [x.strip() for x in m.group(2).split(",")]
            if any(x in ("svar", "vvar", "od") for x in ps):
                continue                                     # string outputs: unknown
            out.setdefault(m.group(1), set()).update(i for i, x in enumerate(ps) if x == "owp")
    return out


OUT = _verilated_outputs()


# ----------------------------------------------------------------------------- parsing
TOK = re.compile(r'"(?:\\.|[^"\\\n])*"|//[^\n]*|/\*.*?\*/|^[ \t]*#[^\n]*|[(){}\[\];]', re.M | re.S)
LEAD = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/|#[^\n]*)*", re.S)


class Src:
    """A piece of C++ with its brackets matched (strings, comments and preprocessor lines
    skipped), for walking statements without rescanning nested blocks."""

    def __init__(self, s):
        self.s = s
        self.pos, self.ch = [], []
        for m in TOK.finditer(s):
            if m.end() - m.start() == 1:
                self.pos.append(m.start())
                self.ch.append(s[m.start()])
        self.cl, st = {}, []
        for k, c in enumerate(self.ch):
            if c in "({[":
                st.append(k)
            elif c in ")}]":
                if not st or "({["[")}]".index(c)] != self.ch[st[-1]]:
                    raise ValueError("unbalanced brackets")
                self.cl[st.pop()] = k
        if st:
            raise ValueError("unbalanced brackets")
        self.ix = {p: k for k, p in enumerate(self.pos)}

    def match(self, i):
        """Position of the bracket closing the one at position i."""
        return self.pos[self.cl[self.ix[i]]]

    def statements(self, lo, hi):
        """Top-level statements of s[lo:hi] as (start, end); an if/else chain is one."""
        s, pos, ch = self.s, self.pos, self.ch
        k, st, out = bisect.bisect_left(pos, lo), lo, []
        while k < len(pos) and pos[k] < hi:
            c = ch[k]
            if c in "([":
                k = self.cl[k] + 1
            elif c == "{":
                e = pos[self.cl[k]]
                k = self.cl[k] + 1
                if not ELSEP.match(s, e + 1, hi) and not DOP.match(s, st):
                    out.append((st, e + 1))
                    st = e + 1
            elif c == ";":
                out.append((st, pos[k] + 1))
                st = pos[k] + 1
                k += 1
            else:
                raise ValueError("unbalanced brackets")
        out.append((st, hi))
        r = []
        for a, b in out:                                 # drop leading blanks, comments, # lines
            a = LEAD.match(s, a, b).end()
            if a < b:
                r.append((a, b))
        if r and r[-1][1] == hi and not s[r[-1][0]:hi].rstrip().endswith((";", "}")):
            raise ValueError("unparsed tail: " + s[r[-1][0]:r[-1][0] + 120])
        return r

    def leaves(self, a, b, guarded, out):
        """Leaf statements of the statement s[a:b] as (start, end, guarded, is_condition)."""
        s = self.s
        m = IFP.match(s, a, b)
        if not m:
            if s[a] == "{":
                for x, y in self.statements(a + 1, self.match(a)):
                    self.leaves(x, y, guarded, out)
                return
            out.append((a, b, guarded, False))
            return
        e = self.match(m.end() - 1)
        out.append((m.end() - 1, e + 1, guarded, True))  # the condition: reads only
        j = LEAD.match(s, e + 1, b).end()
        if s[j] == "{":
            k = self.match(j)
            for x, y in self.statements(j + 1, k):
                self.leaves(x, y, True, out)
            j = k + 1
        else:
            x, y = self.statements(j, b)[0]
            self.leaves(x, y, True, out)
            j = y
        m = ELSEP.match(s, j, b)
        if m:
            self.leaves(m.end(), b, True, out)


def match(s, i):
    """Index of the parenthesis closing the one at s[i] (for short strings)."""
    d = 0
    for m in TOK.finditer(s, i):
        c = s[m.start()]
        if m.end() - m.start() != 1:
            continue
        if c == "(":
            d += 1
        elif c == ")":
            d -= 1
            if d == 0:
                return m.start()
    raise ValueError("unbalanced brackets")


def _split_args(s):
    out, d, st = [], 0, 0
    for i, c in enumerate(s):
        if c in "([{":
            d += 1
        elif c in ")]}":
            d -= 1
        elif c == "," and d == 0:
            out.append(s[st:i])
            st = i + 1
    out.append(s[st:])
    return [x.strip() for x in out]


def _top_assign(s):
    """(position, operator) of the first assignment outside brackets, or None."""
    d = 0
    for i, c in enumerate(s):
        if c in "([{":
            d += 1
        elif c in ")]}":
            d -= 1
        elif c == "=" and d == 0:
            if s[i + 1:i + 2] == "=" or s[i - 1] in "!<>=" and s[i - 2:i] not in ("<<", ">>"):
                return None
            if s[i - 2:i] in ("<<", ">>"):
                return i, s[i - 2:i + 1]
            if s[i - 1] in "+-*/%|&^":
                return i, s[i - 1:i + 1]
            return i, "="
    return None


def effects(s):
    """Of one leaf statement: reads [(member, constant index or None)], kills [(member,
    index)] (members it overwrites whole, or one constant word of), and writes {member}.
    A statement it does not understand reads and writes every member it names."""
    s = s.strip().rstrip(";").strip()
    R, K, W = [], [], set()

    def rd(t):
        outs = []
        for m in re.finditer(r"\b(VL_\w+)\(", t):
            pos = OUT.get(m.group(1))
            if pos is None:
                outs.append((None, None))               # unknown macro: everything may be written
                continue
            if pos:
                a = _split_args(t[m.end():match(t, m.end() - 1)])
                for p in pos:
                    if p < len(a):
                        for x in MEMB.findall(a[p]):
                            W.add(x)
                            if FULL.match(m.group(1)):
                                outs.append((x, a[p]))
        tt = t
        for x, a in outs:
            if x is None:
                W.update(MEMB.findall(t))
            elif re.fullmatch(r"vlSelfRef\.\w+", a):
                pat = re.escape(a) + r"\b"
                if len(re.findall(pat, tt)) == 1:       # (not also an input of the macro)
                    tt = re.sub(pat, "", tt, count=1)
                K.append((x, None))
        for x, i in MEMI.findall(tt):
            R.append((x, i or None))

    if not s:
        return R, K, W
    m = re.match(r"(\w+)\(", s)
    if s.startswith("("):
        rd(s)
        return R, [], W
    if m and m.group(1).startswith("VL_") and match(s, m.end() - 1) == len(s) - 1:
        rd(s)
        return R, K, W
    q = _top_assign(s)
    if q and not re.match(r"(for|while|do|switch)\b|\{", s):
        i, op = q
        lhs, rhs = s[:i + 1 - len(op)].strip(), s[i + 1:]
        k = re.match(r"(?:vlSelfRef\.(\w+)((?:\[.*\])?)|([A-Za-z_][\w<>, ]*(?:/\*[^*]*\*/)?\s*\w+|\w+)(\[.*\])?)$",
                     lhs, re.S)
        rd(rhs)
        K = []                                          # (outputs of macros inside an expression are not kills)
        if k and k.group(1):
            x, idx = k.group(1), k.group(2)
            W.add(x)
            for y in MEMB.findall(idx):
                R.append((y, None))
            if op != "=":
                R.append((x, None))
            elif not idx:
                K.append((x, None))
            elif re.fullmatch(r"\[(?:0x)?[0-9a-fA-F]+U?\]", idx):
                K.append((x, idx))
        elif k:                                         # a local
            for y in MEMB.findall(lhs):
                R.append((y, None))
        else:
            for y in MEMB.findall(lhs):
                W.add(y)
                R.append((y, None))
        return R, K, W
    for y in MEMB.findall(s):                           # anything else: reads and writes all it names
        W.add(y)
        R.append((y, None))
    rd(s)
    return R, [], W


GTOK = re.compile(r"\s*(?:(0x[0-9a-fA-F]+|\d+)ULL|vlSelfRef\.__V(\w+)Triggered(?:\.word\(|\[)((?:0x)?[0-9a-fA-F]+)U[)\]]"
                  r"|([&|()]|!=))")


def guard_terms(e, reg):
    """A call guard such as `(0xfULL & (vlSelfRef.__VnbaTriggered.word(0U) | ...)) | ...` as
    [(trigger word, mask)] whose OR is the guard; None if it is not such an expression."""
    toks, i = [], 0
    while i < len(e):
        m = GTOK.match(e, i)
        if not m:
            if e[i:].strip():
                return None
            break
        if m.group(1):
            toks.append(("c", int(m.group(1), 0)))
        elif m.group(2):
            if m.group(2) != reg:
                return None
            toks.append(("w", int(m.group(3), 0)))
        else:
            toks.append((m.group(4), None))
        i = m.end()
    k = [0]

    def peek():
        return toks[k[0]][0] if k[0] < len(toks) else None

    def cmp():                                          # (Verilator 5.050+: `(mask & word) != 0ULL`)
        v = orx()
        if peek() == "!=":
            k[0] += 1
            if atom() != ("c", 0):
                raise ValueError
        return v

    def atom():
        t, v = toks[k[0]]
        k[0] += 1
        if t == "(":
            v = cmp()
            if peek() != ")":
                raise ValueError
            k[0] += 1
            return v
        if t == "c":
            return "c", v
        if t == "w":
            return "t", {v: (1 << 64) - 1}
        raise ValueError

    def andx():
        v = atom()
        while peek() == "&":
            k[0] += 1
            u = atom()
            if v[0] == "c" and u[0] == "c":
                v = ("c", v[1] & u[1])
            elif v[0] == "c" or u[0] == "c":
                c, x = (v, u) if v[0] == "c" else (u, v)
                v = ("t", {w: mk & c[1] for w, mk in x[1].items()})
            else:
                raise ValueError
        return v

    def orx():
        v = andx()
        while peek() == "|":
            k[0] += 1
            u = andx()
            if v[0] != "t" or u[0] != "t":
                raise ValueError
            d = dict(v[1])
            for w, mk in u[1].items():
                d[w] = d.get(w, 0) | mk
            v = ("t", d)
        return v
    try:
        v = cmp()
    except (ValueError, IndexError):
        return None
    if k[0] != len(toks) or v[0] != "t":
        return None
    return sorted((w, mk) for w, mk in v[1].items() if mk)


def rough_writes(t):
    """Members a piece of scheduling code may write (assignments, writing methods, macro
    outputs, memcpy/memset destinations, increments)."""
    w = {m.group(1)[len("vlSelfRef."):] for m in ASSIGN.finditer(t) if m.group(1).startswith("vlSelfRef.")}
    w |= set(re.findall(r"vlSelfRef\.(\w+)(?:\[[^\]]*\])*\.(?:set|clear|thisOr|andNot|assign|fill)\(", t))
    w |= set(re.findall(r"(?:memcpy|memset|memmove)\(\s*&?\s*vlSelfRef\.(\w+)", t))
    for a, b in re.findall(r"(?:\+\+|--)\s*vlSelfRef\.(\w+)|vlSelfRef\.(\w+)\s*(?:\+\+|--)", t):
        w.add(a or b)
    for m in re.finditer(r"\b(VL_\w+)\(", t):
        pos = OUT.get(m.group(1))
        a = _split_args(t[m.end():match(t, m.end() - 1)])
        for p in (range(len(a)) if pos is None else pos):
            if p < len(a):
                w |= set(MEMB.findall(a[p]))
    return w


def ctype(t):
    """(size, alignment) of a member type, or None if not plain data."""
    t = re.sub(r"/\*.*?\*/", "", t).strip().replace("::", "")
    base = {"CData": (1, 1), "SData": (2, 2), "IData": (4, 4), "EData": (4, 4), "QData": (8, 8),
            "double": (8, 8), "float": (4, 4)}
    if t in base:
        return base[t]
    m = re.fullmatch(r"VlWide<(\d+)>", t)
    if m:
        return 4 * int(m.group(1)), 4
    m = re.fullmatch(r"VlUnpacked<(.*),\s*(\d+)>", t)
    if m:
        e = ctype(m.group(1))
        return (e[0] * int(m.group(2)), e[1]) if e else None
    return None


REGIONS = ("eval_ico", "eval_act", "eval_nba")
PORT = re.compile(r"VL_(IN|OUT|INOUT)(8|16|64|W)?\((\w+),(\d+),(\d+)(?:,(\d+))?\)$")
PTYPE = {"8": "CData", "16": "SData", None: "IData", "64": "QData"}


def _chunk_align(gi, ci, inputs_first):
    """Alignment of chunk ci of member group gi: 64 for the first, 32 for the one after the
    input ports (so that the ports' copy is whole 32-byte blocks), else 8."""
    return 64 if gi == 0 and ci == 0 else 32 if ci == 0 and gi == 1 and inputs_first else 8


class Model:
    def __init__(self, md):
        self.md = md
        hdrs = glob.glob(os.path.join(md, "*___024root.h"))
        if len(hdrs) != 1:
            raise ValueError("no root header")
        self.hdr = hdrs[0]
        self.R = R = os.path.basename(self.hdr)[:-2]
        self.V = R[:-len("___024root")]
        extra = [h for h in glob.glob(os.path.join(md, f"{self.V}*.h")) if not re.search(
            r"(___024root|__Syms|__pch|__Dpi|__ver|__024unit)\.h$|/" + re.escape(self.V) + r"\.h$", h)]
        if extra:
            raise ValueError("model has classes besides the root: " + os.path.basename(extra[0]))
        self.files = {}                                  # path -> text (ports flattened)
        raw = open(self.hdr).read()
        if MARK in raw:
            raise ValueError("already applied")
        # Verilator 5.050 and later: the evaluation loop is in the runtime library, regions
        # are entered through eval_sample / eval_body__{ico,act,nba}, trigger vectors are
        # arrays of words, and the ports are members of a struct __VprimaryPorts (flattened
        # here into plain members of the root, in every file that names them)
        self.new = "// TOP LEVEL PORTS\n" in raw
        self.h = self.read(self.hdr)
        self._members()
        mk = open(os.path.join(md, f"{self.V}_classes.mk")).read()
        live = set(re.findall(r"\b(" + re.escape(R) + r"__\w+)", mk))
        fre = re.compile(r"^((?:VL_INLINE_OPT |VL_ATTR_COLD )*)(void|bool) " + R + r"___(\w+)\(" + R +
                         r"\* vlSelf\) \{\n(.*?)^\}\n", re.S | re.M)
        self.F, self.pool = {}, {}
        for f in sorted(glob.glob(os.path.join(md, R + ("__*.cpp" if self.new else "__DepSet_*.cpp")))):
            if f.endswith("__Slow.cpp") or os.path.basename(f)[:-4] not in live:
                continue
            txt = self.read(f)
            for m in re.finditer(r"^extern const [^;]*\b(" + re.escape(self.V) + r"__ConstPool__\w+);$", txt, re.M):
                self.pool[m.group(1)] = m.group(0)
            for m in fre.finditer(txt):
                self.F[m.group(3)] = dict(file=f, ret=m.group(2), body=m.group(4), bstart=m.start(4))
        if self.new:
            # region -> the function holding its list of guarded calls
            self.regfn = {"eval_ico": "eval_body__ico", "eval_act": "eval_body__act", "eval_nba": "eval_body__nba"}
            for need in ("eval_sample", "eval_body__nba", "eval_triggers_vec__act"):
                if need not in self.F:
                    raise ValueError("no " + need)
            self.ico = "eval_body__ico" in self.F
            if "Inlined CFunc" in self.F["eval_body__nba"]["body"]:
                raise ValueError("generated functions inlined (verilate with -fno-inline-cfuncs)")
        else:
            self.regfn = {r: r for r in REGIONS}
            for need in ("eval", "eval_act", "eval_nba", "eval_triggers__act", "eval_phase__act", "eval_phase__nba"):
                if need not in self.F:
                    raise ValueError("no " + need)
            self.ico = "eval_ico" in self.F              # (no input-combinational logic: no ico region)
            if self.ico != ("eval_phase__ico" in self.F):
                raise ValueError("unrecognised ico region")
        if "__Vm_threadPoolp" in self.F[self.regfn["eval_nba"]]["body"] or "__Vm_mtaskstate" in self.h or \
                "threadPoolp" in self.h:
            raise ValueError("multithreaded model")

    def read(self, path):
        """A generated file, with the ports of a Verilator 5.050+ model as plain root members."""
        if path not in self.files:
            t = open(path).read()
            if self.new:
                t = t.replace("__VprimaryPorts.", "")
                m = re.search(r"\n    // TOP LEVEL PORTS\n    union \{\n        struct \{\n(.*?)\n        \} __VprimaryPorts;\n"
                              r"    \};\n", t, re.S)
                if m:
                    ports = "\n".join(ln[8:] if ln.startswith("        ") else ln for ln in m.group(1).split("\n"))
                    t = t[:m.start()] + "\n    // TOP LEVEL PORTS\n" + ports + "\n" + t[m.end():]
                elif "__VprimaryPorts" in t:
                    raise ValueError("unrecognised ports in " + os.path.basename(path))
            self.files[path] = t
        return self.files[path]

    def _members(self):
        self.head = "    // TOP LEVEL PORTS\n" if self.new else "    // DESIGN SPECIFIC STATE\n"
        a = self.h.find(self.head)
        b = self.h.find("    // INTERNAL VARIABLES\n")
        if a < 0 or b < a:
            raise ValueError("unrecognised root header")
        self.region = (a, b)
        self.mem = {}                                    # name -> dict(line, size (bytes, align) or None, port)
        for ln in self.h[a:b].split("\n"):
            s = ln.strip()
            if not s or s.startswith("//") or s in ("struct {", "};"):
                continue
            m = PORT.match(s.rstrip(";"))
            if m:
                if m.group(1) == "INOUT":
                    raise ValueError("inout port")
                t = f"VlWide<{m.group(6)}>" if m.group(2) == "W" else PTYPE[m.group(2)]
                self.mem[m.group(3)] = dict(line=ln, size=ctype(t), port=m.group(1))
                continue
            m = re.fullmatch(r"(.*?)\s*(\w+)\s*;", s)
            if not m:
                raise ValueError("unrecognised header line: " + s[:80])
            self.mem[m.group(2)] = dict(line=ln, size=ctype(m.group(1)), port=None)
        self.words = {x: v["size"][0] // 4 for x, v in self.mem.items()
                      if v["size"] and re.search(r"VlWide<\d+>\s*(/\*[^*]*\*/)?\s*\w+\s*;|VL_(IN|OUT)W\(", v["line"])}

    def body(self, fn):
        """(function body, start of its statements after `// Body`)"""
        b = self.F[fn]["body"]
        i = b.find("    // Body\n")
        if i >= 0:
            return b, i + len("    // Body\n")
        p = "auto& vlSelfRef = std::ref(*vlSelf).get();\n"
        if b.endswith(p):                                # (an empty function has no marker)
            return b, len(b)
        raise ValueError(f"{fn}: no body marker")

    def analyse(self, fn):
        """(upward-exposed reads, writes, why impure ([] if pure), [(start, end, writes,
        is_condition) of the leaf statements])"""
        b = self.F[fn]["body"]
        i = b.find("auto& vlSelfRef = std::ref(*vlSelf).get();\n")
        if i < 0:
            raise ValueError(f"{fn}: unrecognised prologue")
        lo = i + len("auto& vlSelfRef = std::ref(*vlSelf).get();\n")
        lv, src = [], Src(b)
        for x, y in src.statements(lo, len(b)):
            src.leaves(x, y, False, lv)
        killed, kw, ue, wr, wl = set(), collections.defaultdict(set), set(), set(), []
        for x, y, guarded, cond in lv:
            R_, K, W = effects(b[x:y])
            for m, i in R_:
                if m not in killed and not (i and i in kw[m]):
                    ue.add(m)
            wr |= W
            wl.append((x, y, W, cond))
            if not guarded:
                for m, i in K:
                    if i is None:
                        killed.add(m)
                    else:
                        kw[m].add(i)
                        if m in self.words and len(kw[m]) >= self.words[m]:
                            killed.add(m)
        txt = re.sub(r'"(?:\\.|[^"\\])*"', '""', b[lo:])
        if re.search(re.escape(self.R) + r"___\w+\(", txt) or "vlSymsp->TOP" in txt:
            raise ValueError(f"{fn} calls other functions of the model")
        calls = set(re.findall(r"(?<![\w:])((?:std::)?[A-Za-z_]\w*+)\s*\(", txt))
        bad = sorted(c for c in calls if not (c in CALLOK or (c in OUT and not IMPURE.match(c))))
        if "vlSymsp" in txt:
            bad.append("vlSymsp")
        bad += sorted((ue | wr) - set(self.mem))         # root members outside the design state
        known = set(self.mem)
        return ue & known, wr & known, bad, wl

    def lists(self):
        """Per region: [the calls in order, for act/nba the guard of each call as
        [(trigger word, mask)] (None if the region is not a plain list of guarded calls),
        the region's statements with split-off parts put back]."""
        R = self.R
        call = re.compile(R + r"___(\w+)\(vlSelf\);")
        out = {}
        for r in ("eval_ico", "eval_act", "eval_nba"):
            rf = self.regfn[r]
            if rf not in self.F:                         # no ico (act) region
                out[r] = [[], None, ""]
                continue
            b, lo = self.body(rf)
            b = b[lo:]
            sub = re.compile(r"[ \t]*" + R + r"___(" + rf + r"__\d+)\(vlSelf\);\n")
            while sub.search(b):                         # Verilator splits long lists: eval_nba__0, ...
                b = sub.sub(lambda m: self.body(m.group(1))[0][self.body(m.group(1))[1]:], b)
            calls, guards = [], []
            reg = {"eval_act": "act", "eval_nba": "nba"}.get(r)
            for x, y in Src(b).statements(0, len(b)):
                s = b[x:y]
                fns = call.findall(s)
                if not fns:
                    raise ValueError(f"{r}: statement without calls: {s[:80]}")
                m = re.fullmatch(r"if \((.*)\) \{\n((?:\s*" + R + r"___\w+\(vlSelf\);\n)+)\s*\}", s, re.S)
                g = guard_terms(m.group(1), reg) if m and reg else None
                for fn in fns:
                    calls.append(fn)
                    guards.append(g)
            ok = reg is not None and all(g is not None for g in guards)
            out[r] = [calls, guards if ok else None, b]
        return out

    def triggers(self):
        """The act triggers in groups that share previous-value variables or temporaries:
        ([(statements, watched members, skippable)], statements that always run, the
        function's prologue and locals, its debug tail, {local: declaration}); None if the
        function is not recognised or has no triggers."""
        if self.new:                                     # (5.050+: the act triggers run on every eval)
            return None
        b, lo = self.body("eval_triggers__act")
        init, tail = b[:lo], ""
        k = b.find("#ifdef VL_DEBUG", lo)
        if k >= 0:
            tail, b = b[k:], b[:k]
        decl = {}
        for ln in init.split("\n"):
            m = DECL.fullmatch(ln.strip().rstrip(";").strip())
            if m and ln.strip().endswith(";"):
                decl[m.group(1)] = ln.strip()
        st = [b[x:y] for x, y in Src(b).statements(lo, len(b))]

        def locals_in(t):
            return {x for x in re.findall(r"\b(\w+)\b", re.sub(r"vlSelfRef\.\w+", "", t)) if x in decl}
        kind, rds = [], []
        for q in st:
            m = DECL.fullmatch(q.rstrip(";").strip())
            if m and "=" not in q:
                decl[m.group(1)] = q.strip()
                kind.append("decl")
                rds.append(set())
                continue
            loc = locals_in(q)
            if q.startswith("vlSelfRef.__VactTriggered.set(") and match(q, q.index("(")) == len(q.rstrip(";")) - 1:
                kind.append("set")
                rds.append(loc)
                continue
            tg, unknown = set(), False
            for m in ASSIGN.finditer(q):
                tg.add(m.group(1))
            for m in re.finditer(r"\b(VL_\w+)\(", q):
                pos = OUT.get(m.group(1))
                if pos is None:
                    unknown = True
                    continue
                a = _split_args(q[m.end():match(q, m.end() - 1)])
                tg |= {a[p] for p in pos if p < len(a)}
            tg = {(re.match(r"vlSelfRef\.\w+|\w+", x) or re.match("", "")).group(0) for x in tg}
            prev = {x for x in tg if x.startswith("vlSelfRef.__Vtrigprevexpr")}
            locs = {x for x in tg if x in decl}
            if unknown or tg - prev - locs or not tg or re.search(r"\b(if|switch|do)\b", q) or "vlSymsp" in q:
                kind.append("post")
            elif prev:
                kind.append("prev")
            else:
                kind.append("temp")
                m3 = re.fullmatch(r"(\w+)\s*=(?!=)(.*)", q.rstrip(";"), re.S)
                if m3 and m3.group(1) in decl:           # a whole new value of the temporary
                    loc = locals_in(m3.group(2)) | {("def", m3.group(1))}
            rds.append(loc)
        if "set" not in kind:
            return None
        par = list(range(len(st)))

        def find(x):
            while par[x] != x:
                par[x] = par[par[x]]
                x = par[x]
            return x
        owner, last = {}, {}                             # prev variable -> statement; local -> its last definition
        for i, q in enumerate(st):
            if kind[i] in ("post", "decl"):
                continue
            for x in set(re.findall(r"vlSelfRef\.(__Vtrigprevexpr\w+)", q)):
                if x in owner:
                    par[find(i)] = find(owner[x])
                else:
                    owner[x] = i
            use = {x for x in rds[i] if not isinstance(x, tuple)}
            for x in use:
                if x in last:
                    par[find(i)] = find(last[x])
            for x in use | {x[1] for x in rds[i] if isinstance(x, tuple)}:
                last[x] = i
        comp = collections.defaultdict(list)
        for i in range(len(st)):
            if kind[i] not in ("post", "decl"):
                comp[find(i)].append(i)
        ingroup, groups = set(), []
        for c in comp.values():
            if not any(kind[i] == "set" for i in c):
                continue
            ingroup |= set(c)
            w = set()
            for i in c:
                w |= {x for x in MEMB.findall(st[i]) if not x.startswith(("__Vtrigprevexpr", "__VactTriggered"))}
            skip = all("__Vtrigprevexpr" in st[i] for i in c if kind[i] == "set")
            groups.append((min(c), [st[i] for i in sorted(c)], w & set(self.mem), skip))
        rest = [i for i in range(len(st)) if i not in ingroup]
        aloc = set()
        for i in rest:
            if kind[i] != "decl":
                aloc |= locals_in(st[i])
        for i in ingroup:                                # a local used both in a group and outside
            if locals_in(st[i]) & aloc:
                return None
        always = [st[i] for i in rest
                  if kind[i] != "decl" or DECL.fullmatch(st[i].rstrip(";").strip()).group(1) in aloc]
        groups = [g[1:] for g in sorted(groups, key=lambda g: g[0])]
        return groups, always, init, tail, decl

    # --------------------------------------------------------------------- plan
    def plan(self):
        L = self.lists()
        order = list(dict.fromkeys(fn for r in REGIONS for fn in L[r][0]))   # functions, first call first
        for fn in order:
            if fn not in self.F:
                raise ValueError("function not found: " + fn)
        # one dirty bit per call (slot); a function called from several places has several, all
        # set when it is marked and all cleared when it runs. Each region starts at a 64-bit word.
        slots, fslots, nxt, rng = {}, collections.defaultdict(list), 0, {}
        for r in REGIONS:
            a = nxt
            slots[r] = []
            for fn in L[r][0]:
                slots[r].append(nxt)
                fslots[fn].append(nxt)
                nxt += 1
            nxt = (nxt + 63) // 64 * 64
            rng[r] = (a // 64, nxt // 64)
        T = self.triggers()
        tg0, ntg = nxt, len(T[0]) if T else 0
        nxt = (nxt + ntg + 63) // 64 * 64
        NW = max(1, nxt // 64)
        A = {fn: self.analyse(fn) for fn in order}
        fi = {fn: i for i, fn in enumerate(order)}

        def slots_of(fis):
            return {n for i in fis for n in fslots[order[i]]}
        # members written outside the gated functions: their readers always run
        volatile = set()
        for fn, f in self.F.items():
            if fn in fi or fn in ("eval_triggers__act", "eval_ico", "eval_act", "eval_nba") or \
                    fn in self.regfn.values() or re.fullmatch(r"eval_(body__)?(ico|act|nba)__\d+", fn):
                continue
            volatile |= rough_writes(f["body"])
        readers, writers = collections.defaultdict(set), collections.defaultdict(set)   # nodes; function indices
        for fn in order:
            ue, wr, bad, wl = A[fn]
            for x in ue:
                readers[x].update(fslots[fn])
            for x in wr:
                writers[x].add(fi[fn])
        ins = {x for x, v in self.mem.items() if v["port"] == "IN"}
        for x in ins:
            if writers.get(x):
                raise ValueError("an input port is written by the model: " + x)
        tw = {}
        if T:
            for g, (q, w, skip) in enumerate(T[0]):
                for x in w:
                    readers[x].add(tg0 + g)
                tw[tg0 + g] = (w, skip)
        always, falways = set(), set()
        for fn in order:
            ue, wr, bad, wl = A[fn]
            if bad or ue & volatile:
                always.update(fslots[fn])
                falways.add(fn)
        for n, (w, skip) in tw.items():
            if not skip or w & (volatile | ins):
                always.add(n)
        size = {x: v["size"] for x, v in self.mem.items()}
        mems = sorted(x for x in writers if size[x] and size[x][0] > BIGMEM and readers.get(x) and x not in volatile)
        opaque = sorted(x for x in writers if not size[x] and readers.get(x) and x not in volatile)
        tracked = set()
        for x in set(writers) | ins:
            if x in volatile or not size[x] or size[x][0] > BIGMEM:
                continue
            if readers.get(x) or (len(writers.get(x, ())) > 1 and self.mem[x]["port"] == "OUT"):
                tracked.add(x)
        if not tracked:
            raise ValueError("nothing to track")
        # layout: one group of members per writer set, input ports first; a group is a run of
        # anonymous structs of at most 64 members, sorted by alignment
        sig = collections.defaultdict(list)
        for x in tracked:
            sig[("in",) if x in ins else tuple(sorted(writers[x]))].append(x)
        keys = sorted(sig, key=lambda k: (-1, ()) if k == ("in",) else (k[0], k))
        lay, off, groups = {}, 0, []
        for gi, k in enumerate(keys):
            xs = sorted(sig[k], key=lambda x: (-size[x][1], -size[x][0], x))
            chunks = [xs[i:i + 64] for i in range(0, len(xs), 64)]
            g0 = None
            for ci, ch in enumerate(chunks):
                al = _chunk_align(gi, ci, keys[0] == ("in",))
                off = (off + al - 1) // al * al
                g0 = off if g0 is None else g0
                for x in ch:
                    off = (off + size[x][1] - 1) // size[x][1] * size[x][1]
                    lay[x] = off
                    off += size[x][0]
                off = (off + al - 1) // al * al
            groups.append((k, g0, off, chunks))
        area = off
        inb = 0
        if keys[0] == ("in",):
            inb = groups[1][1] if len(groups) > 1 else (groups[0][2] + 31) // 32 * 32
        DL, dlix = [], {}

        def deps(ns):
            byw = collections.defaultdict(int)
            for n in ns:
                byw[n // 64] |= 1 << (n % 64)
            key = tuple(sorted(byw.items()))
            if not key:
                return 0, 0
            if key not in dlix:
                dlix[key] = (len(DL), len(DL) + len(key))
                DL.extend(key)
            return dlix[key]
        nwd = area // 8 + 8
        word = collections.defaultdict(list)
        for x in tracked:
            if not readers.get(x):
                continue
            o, n = lay[x], size[x][0]
            d = deps(readers[x])
            for w in range(o // 8, (o + n - 1) // 8 + 1):
                lo_, hi_ = max(o - 8 * w, 0), min(o + n - 8 * w, 8)
                word[w].append(((((1 << (8 * (hi_ - lo_))) - 1) << (8 * lo_)), d))
        WI, MK = [], []
        for w in range(nwd + 1):
            WI.append(len(MK))
            by = {}
            for msk, d in word.get(w, ()):
                by[d] = by.get(d, 0) | msk
            MK += [(m, d[0], d[1]) for d, m in sorted(by.items())]
        # per function: segments (address order) with the other writers of each, memory flags,
        # writes of members that are neither compared nor flagged (opaque), its slots
        gofn = collections.defaultdict(list)
        for k, g0, g1, ch in groups:
            if k != ("in",):
                for i in k:
                    gofn[i].append((g0, g1, k))
        mt = {x: i for i, x in enumerate(mems)}
        SG, FN, MW, maxb = [], [], [], 0
        for i, fn in enumerate(order):
            ue, wr, bad, wl = A[fn]
            seg = []
            for g0, g1, k in sorted(gofn[i]):
                d = deps(slots_of(set(k) - {i}))
                if seg and g0 - seg[-1][1] <= 32 and seg[-1][2] == d:
                    seg[-1][1] = g1
                else:
                    seg.append([g0, g1, d])
            s0 = len(SG)
            for g0, g1, d in seg:
                SG.append((g0, (g1 - g0 + 31) // 32, d[0], d[1]))
            maxb = max(maxb, sum(s[1] for s in SG[s0:]))
            m0 = len(MW)
            for x in sorted(wr & set(mems)):
                MW.append((mt[x],) + deps(readers[x] | slots_of(writers[x] - {i})))
            xr = set()
            for x in wr & set(opaque):
                xr |= readers[x] | slots_of(writers[x] - {i})
            FN.append((fn, s0, len(SG)) + deps(xr) + (m0, len(MW)) + deps(fslots[fn]))
        if 32 * maxb > MAXSTACK:
            raise ValueError(f"a function writes {32 * maxb} tracked bytes")
        GD, GW = {}, []
        for r in ("eval_act", "eval_nba"):
            calls, guards, _ = L[r]
            if guards is not None:
                for n, g in zip(slots[r], guards):
                    GD[n] = (len(GW), len(GW) + len(g))
                    GW.extend(g)
        return dict(L=L, order=order, slots=slots, fslots=fslots, rng=rng, T=T, tg0=tg0, ntg=ntg, NW=NW, A=A,
                    groups=groups, lay=lay, area=area, DL=DL, WI=WI, MK=MK, SG=SG, FN=FN, MW=MW, maxb=maxb, mems=mems,
                    GD=GD, GW=GW, always=always, falways=falways, inb=inb, tracked=tracked, volatile=volatile,
                    opaque=opaque, nslot=tg0)

    # --------------------------------------------------------------------- emit
    def header(self, P):
        a, b = self.region
        moved = P["tracked"]
        keep = []
        for ln in self.h[a:b].split("\n"):
            s = ln.strip()
            nm = None
            if s not in ("struct {", "};"):
                m = PORT.match(s.rstrip(";")) or re.fullmatch(r".*?\s*(\w+)\s*;", s)
                nm = m and (m.group(3) if m.re is PORT else m.group(1))
            if nm not in moved:
                keep.append(ln)
        txt = re.sub(r"\n    struct \{\n    \};", "", "\n".join(keep))
        G = [f"    {MARK}: tracked members by writer set (input ports first)"]
        infirst = P["groups"][0][0] == ("in",)
        for gi, (k, g0, g1, chunks) in enumerate(P["groups"]):
            for ci, ch in enumerate(chunks):
                G.append("    struct {")
                for j, x in enumerate(ch):
                    G.append("        " + (f"alignas({_chunk_align(gi, ci, infirst)}) " if j == 0 else "") +
                             self.mem[x]["line"].strip())
                G.append("    };")
        nmw = max(1, (len(P["mems"]) + 63) // 64)
        G += [f"    {MARK}: gate state",
              "    alignas(32) char __VgPad[32];",
              f"    alignas(32) char __VgShadow[{max(32, P['inb'])}];",
              f"    uint64_t __VgDirty[{P['NW']}];",
              f"    uint64_t __VgMem[{nmw}];",
              "    uint64_t __VgRuns = 0;",
              "    uint64_t __VgIdle = 0;",
              "    CData __VgOn = 1;",
              "    CData __VgReady = 0;"]
        head = self.head
        if not txt.startswith(head):
            raise ValueError("unrecognised root header")
        return self.h[:a] + head + "\n".join(G) + "\n" + txt[len(head):] + self.h[b:]

    def cpp(self, P):
        R, V = self.R, self.V
        order, fslots = P["order"], P["fslots"]
        first = P["groups"][0][3][0][0]
        tgen = self._tgroups(P)
        ent = self._entry(P)
        both = tgen + ent
        nmw = max(1, (len(P["mems"]) + 63) // 64)
        C = [f"// {MARK[3:]}: change-gated evaluation (generated by tools/nbagate.py)",
             f'#include "{V}__pch.h"', f'#include "{R}.h"', "#include <cstddef>", "#include <cstring>",
             '#pragma GCC diagnostic ignored "-Winvalid-offsetof"']
        used = set(re.findall(r"\b(" + re.escape(V) + r"__ConstPool__\w+)", both))
        C += [self.pool[x] for x in sorted(used) if x in self.pool]
        mine = {"eval", "eval_phase__ico", "eval_phase__act", "eval_phase__nba", "eval_ico", "eval_act", "eval_nba",
                "eval_triggers__act", "eval_sample"} | set(self.regfn.values())
        protos = (set(re.findall(re.escape(R) + r"___(\w+)\(", both)) | set(order)) - {x + "__ng" for x in mine}
        for fn in sorted(protos):
            C.append(f"{self.F[fn]['ret'] if fn in self.F else 'void'} {R}___{fn}({R}* vlSelf);")
        for fn in sorted(mine & set(self.F)):
            C.append(f"{self.F[fn]['ret']} {R}___{fn}__ng({R}* vlSelf);")
        valid, alw = [0] * P["NW"], [0] * P["NW"]
        for n in [n for fn in order for n in fslots[fn]] + [P["tg0"] + g for g in range(P["ntg"])]:
            valid[n // 64] |= 1 << (n % 64)
        for n in P["always"]:
            alw[n // 64] |= 1 << (n % 64)
        maxn = P["nslot"]
        fnrow = {}
        for fn, s0, s1, x0, x1, m0, m1, c0, c1 in P["FN"]:
            for n in fslots[fn]:
                fnrow[n] = f"{{&{R}___{fn}, {s0}, {s1}, {x0}, {x1}, {m0}, {m1}, {c0}, {c1}}}"

        def arr(t, name, rows, empty):
            body = ",\n  ".join(", ".join(rows[i:i + 16]) for i in range(0, len(rows), 16))
            return f"const {t} {name}[] = {{" + (body or empty) + "};"
        C += ["namespace {",
              f"using Root = {R};",
              "typedef uint64_t ng_v4 __attribute__((vector_size(32), aligned(8), may_alias));",
              f"constexpr size_t NG_BASE = offsetof(Root, {first});",
              'static_assert(NG_BASE % 64 == 0, "nbagate: tracked area alignment");']
        for k, g0, g1, chunks in P["groups"]:
            for ch in chunks:
                for x in dict.fromkeys((ch[0], ch[-1])):
                    C.append(f"static_assert(offsetof(Root, {x}) == NG_BASE + {P['lay'][x]}, \"nbagate: layout\");")
        C += [f"static_assert(offsetof(Root, __VgPad) >= NG_BASE + {P['area']}, \"nbagate: layout\");",
              f"static_assert(offsetof(Root, __VgPad) + 32 <= offsetof(Root, __VgShadow), \"nbagate: layout\");",
              "struct NgDep { uint64_t m; uint32_t w; };",
              "struct NgMask { uint64_t m; uint32_t d0, d1; };",
              "struct NgSeg { uint32_t off, n4, d0, d1; };",
              "struct NgFn { void (*fn)(Root*); uint32_t s0, s1, x0, x1, m0, m1, c0, c1; };",
              "struct NgMw { uint32_t k, d0, d1; };",
              "struct NgRange { uint32_t a, b; };",
              arr("NgDep", "NG_DL", [f"{{{m:#x}ull, {w}}}" for w, m in P["DL"]], "{0, 0}"),
              arr("uint32_t", "NG_WI", [str(x) for x in P["WI"]], "0"),
              arr("NgMask", "NG_MK", [f"{{{m:#x}ull, {d0}, {d1}}}" for m, d0, d1 in P["MK"]], "{0, 0, 0}"),
              arr("NgSeg", "NG_SG", [f"{{{o}, {n4}, {d0}, {d1}}}" for o, n4, d0, d1 in P["SG"]], "{0, 0, 0, 0}"),
              arr("NgFn", "NG_FN", [fnrow.get(n, "{nullptr, 0, 0, 0, 0, 0, 0, 0, 0}") for n in range(maxn)], ""),
              arr("NgMw", "NG_MW", [f"{{{k}, {d0}, {d1}}}" for k, d0, d1 in P["MW"]], "{0, 0, 0}"),
              arr("NgRange", "NG_GD", [f"{{{a}, {b}}}" for a, b in (P["GD"].get(n, (0, 0)) for n in range(maxn))], ""),
              arr("NgDep", "NG_GW", [f"{{{m:#x}ull, {w}}}" for w, m in P["GW"]], "{0, 0}"),
              arr("uint64_t", "NG_VALID", [f"{x:#x}ull" for x in valid], "0"),
              arr("uint64_t", "NG_ALWAYS", [f"{x:#x}ull" for x in alw], "0"),
              f"constexpr uint32_t NG_NW = {P['NW']}, NG_NMW = {nmw}, NG_IN4 = {P['inb'] // 32}, "
              f"NG_MAXB = {max(1, P['maxb'])};",
              RUNTIME.replace("tv.word(NG_GW[k].w)", "tv[NG_GW[k].w]") if self.new else RUNTIME,
              tgen, "}  // namespace", ent]
        return "\n".join(C) + "\n"

    def _tgroups(self, P):
        """Act-trigger group functions (in the anonymous namespace)."""
        T = P["T"]
        if not T:
            return ""
        groups, always, init, tail, decl = T
        out = []
        for g, (q, w, skip) in enumerate(groups):
            body = "\n".join("    " + s for s in q)
            ds = [d for x, d in decl.items() if re.search(r"\b" + x + r"\b", body)]
            out.append(f"void ng_tg{g}(Root* vlSelf) {{\n    auto& vlSelfRef = *vlSelf;\n" +
                       "".join(f"    {d}\n" for d in ds) + body + "\n}")
        out.append("void (*const NG_TG[])(Root*) = {" + ", ".join(f"&ng_tg{g}" for g in range(len(groups))) + "};")
        return "\n".join(out)

    def _entry(self, P):
        """Copies of the evaluation functions that use the gate (after the namespace)."""
        R = self.R
        L = P["L"]
        if self.new:
            return self._entry_new(P)
        ren = {f"{R}___{x}(vlSelf)": f"{R}___{x}__ng(vlSelf)" for x in
               ("eval_phase__ico", "eval_phase__act", "eval_phase__nba", "eval_ico", "eval_act", "eval_nba",
                "eval_triggers__act")}
        out = []

        def copy(fn, body):
            for a, b in ren.items():
                body = body.replace(a, b)
            return f"{self.F[fn]['ret']} {R}___{fn}__ng({R}* vlSelf) {{\n{body}}}\n"
        for fn in ("eval_phase__ico", "eval_phase__act", "eval_phase__nba"):
            if fn in self.F:
                out.append(copy(fn, self.F[fn]["body"]))
        b, lo = self.body("eval")
        out.append(copy("eval", b[:lo] + "    ng_inputs(vlSelf);\n" + b[lo:]))
        pre = "    auto& vlSelfRef = *vlSelf;\n    (void)vlSelfRef;\n"
        call = re.compile(re.escape(R) + r"___(\w+)\(vlSelf\);")

        def textual(text, sl):
            it = iter(sl)

            def one(m):
                n = next(it)
                return f"if (ng_dirty(vlSelf, {n})) ng_run(vlSelf, {n});"
            return call.sub(one, text)
        if self.ico:
            ico = textual(L["eval_ico"][2], P["slots"]["eval_ico"])
            out.append(f"void {R}___eval_ico__ng({R}* vlSelf) {{\n{pre}{ico}}}\n")
        for r, tv in (("eval_act", "__VactTriggered"), ("eval_nba", "__VnbaTriggered")):
            calls, guards, flat = L[r]
            w0, w1 = P["rng"][r]
            if guards is not None:
                out.append(f"void {R}___{r}__ng({R}* vlSelf) {{ ng_scan(vlSelf, vlSelf->{tv}, {w0}, {w1}); }}\n")
            else:
                out.append(f"void {R}___{r}__ng({R}* vlSelf) {{\n{pre}{textual(flat, P['slots'][r])}}}\n")
        T = P["T"]
        if T:
            groups, always, init, tail, decl = T
            tw0, tw1 = P["tg0"] // 64, (P["tg0"] + P["ntg"] + 63) // 64
            body = (init + "    vlSelfRef.__VactTriggered.clear();\n"
                    f"    for (uint32_t w = {tw0}; w < {tw1}; w++) {{\n"
                    "        uint64_t m = vlSelfRef.__VgDirty[w] | NG_ALWAYS[w];\n"
                    "        vlSelfRef.__VgDirty[w] = 0;\n"
                    f"        for (; m; m &= m - 1) NG_TG[64 * (w - {tw0}) + __builtin_ctzll(m)](vlSelf);\n"
                    "    }\n" + "".join("    " + s + "\n" for s in always) + tail)
            out.append(f"void {R}___eval_triggers__act__ng({R}* vlSelf) {{\n{body}}}\n")
        else:
            out.append(copy("eval_triggers__act", self.F["eval_triggers__act"]["body"]))
        return "\n".join(out)


    def _entry_new(self, P):
        """Verilator 5.050+: gated region bodies, entered from the originals when __VgOn."""
        R, L = self.R, P["L"]
        pre = "    auto& vlSelfRef = *vlSelf;\n    (void)vlSelfRef;\n"
        call = re.compile(re.escape(R) + r"___(\w+)\(vlSelf\);")

        def textual(text, sl):
            it = iter(sl)

            def one(m):
                n = next(it)
                return f"if (ng_dirty(vlSelf, {n})) ng_run(vlSelf, {n});"
            return call.sub(one, text)
        out = [f"void {R}___eval_sample__ng({R}* vlSelf) {{ ng_inputs(vlSelf); }}\n"]
        for r, tv in (("eval_ico", "__VicoTriggered"), ("eval_act", "__VactTriggered"), ("eval_nba", "__VnbaTriggered")):
            rf = self.regfn[r]
            if rf not in self.F:
                continue
            calls, guards, flat = L[r]
            w0, w1 = P["rng"][r]
            if guards is not None and r != "eval_ico":
                out.append(f"void {R}___{rf}__ng({R}* vlSelf) {{ ng_scan(vlSelf, vlSelf->{tv}, {w0}, {w1}); }}\n")
            else:
                out.append(f"void {R}___{rf}__ng({R}* vlSelf) {{\n{pre}{textual(flat, P['slots'][r])}}}\n")
        return "\n".join(out)

    def hooks(self):
        """Verilator 5.050+: (function, statement inserted at its start) entering the gated path."""
        R = self.R
        h = [("eval_sample", f"    if (vlSelfRef.__VgOn) {R}___eval_sample__ng(vlSelf);\n"
                             "    else vlSelfRef.__VgReady = 0;\n")]
        for r in REGIONS:
            rf = self.regfn[r]
            if rf in self.F:
                h.append((rf, f"    if (vlSelfRef.__VgOn) {{\n        {R}___{rf}__ng(vlSelf);\n        return;\n    }}\n"))
        return h


RUNTIME = r'''
inline void ng_mark(Root* r, uint32_t a, uint32_t b) {
  uint64_t* const d = r->__VgDirty;
  for (uint32_t k = a; k < b; k++) d[NG_DL[k].w] |= NG_DL[k].m;
}
// n4 blocks of the tracked area at byte offset off, old (a) and current (b): marks the readers
// of the words that differ
inline bool ng_diff(Root* r, uint32_t off, const ng_v4* a, const ng_v4* b, uint32_t n4) {
  bool ch = false;
  for (uint32_t i = 0; i < n4; i++) {
    const ng_v4 x = a[i] ^ b[i];
    if (__builtin_expect((x[0] | x[1] | x[2] | x[3]) != 0, 0)) {
      ch = true;
      const uint32_t w = off / 8 + 4 * i;
      for (uint32_t j = 0; j < 4; j++)
        if (const uint64_t y = x[j])
          for (uint32_t k = NG_WI[w + j], e = NG_WI[w + j + 1]; k < e; k++)
            if (y & NG_MK[k].m) ng_mark(r, NG_MK[k].d0, NG_MK[k].d1);
    }
  }
  return ch;
}
// run function f: save what it writes, call it, mark the dependents of what changed
void ng_run(Root* r, uint32_t f) {
  const NgFn& F = NG_FN[f];
  const char* const A = (const char*)r + NG_BASE;
  ng_v4 old[NG_MAXB];
  ng_v4* o = old;
  for (uint32_t s = F.s0; s < F.s1; s++) {
    const NgSeg& S = NG_SG[s];
    const ng_v4* const p = (const ng_v4*)(A + S.off);
    for (uint32_t i = 0; i < S.n4; i++) o[i] = p[i];
    o += S.n4;
  }
  for (uint32_t k = F.c0; k < F.c1; k++) r->__VgDirty[NG_DL[k].w] &= ~NG_DL[k].m;   // all its slots
  F.fn(r);
  bool ch = false;
  o = old;
  for (uint32_t s = F.s0; s < F.s1; s++) {
    const NgSeg& S = NG_SG[s];
    if (ng_diff(r, S.off, o, (const ng_v4*)(A + S.off), S.n4)) {
      ch = true;
      ng_mark(r, S.d0, S.d1);
    }
    o += S.n4;
  }
  for (uint32_t j = F.m0; j < F.m1; j++) {
    const uint32_t k = NG_MW[j].k;
    if (r->__VgMem[k >> 6] >> (k & 63) & 1) {
      r->__VgMem[k >> 6] &= ~(1ULL << (k & 63));
      ng_mark(r, NG_MW[j].d0, NG_MW[j].d1);
      ch = true;
    }
  }
  if (F.x1 > F.x0) {
    ng_mark(r, F.x0, F.x1);
    ch = true;
  }
  r->__VgRuns++;
  r->__VgIdle += !ch;
}
inline bool ng_dirty(Root* r, uint32_t f) {
  return ((r->__VgDirty[f >> 6] | NG_ALWAYS[f >> 6]) >> (f & 63)) & 1;
}
// the functions of words [w0, w1), in order: those dirty whose triggers fired
template <class TV>
void ng_scan(Root* r, const TV& tv, uint32_t w0, uint32_t w1) {
  for (uint32_t w = w0; w < w1; w++) {
    uint64_t m = r->__VgDirty[w] | NG_ALWAYS[w];
    while (m) {
      const uint32_t b = __builtin_ctzll(m), f = 64 * w + b;
      uint64_t en = 0;
      for (uint32_t k = NG_GD[f].a; k < NG_GD[f].b; k++) en |= tv.word(NG_GW[k].w) & NG_GW[k].m;
      if (en) ng_run(r, f);
      m = (r->__VgDirty[w] | NG_ALWAYS[w]) & (~1ULL << b);
    }
  }
}
// start of a gated eval: on the first, everything is dirty; then mark the readers of changed ports
void ng_inputs(Root* r) {
  const char* const A = (const char*)r + NG_BASE;
  if (!r->__VgReady) {
    for (uint32_t w = 0; w < NG_NW; w++) r->__VgDirty[w] = NG_VALID[w];
    for (uint32_t w = 0; w < NG_NMW; w++) r->__VgMem[w] = 0;
    std::memcpy(r->__VgShadow, A, 32 * NG_IN4);
    r->__VgReady = 1;
    return;
  }
  if (NG_IN4 && ng_diff(r, 0, (const ng_v4*)r->__VgShadow, (const ng_v4*)A, NG_IN4))
    std::memcpy(r->__VgShadow, A, 32 * NG_IN4);
}
'''


def summary(P):
    fa = len(P["falways"])
    ta = len([n for n in P["always"] if n >= P["tg0"]])
    ns = sum(map(len, P["slots"].values()))
    return (f"{len(P['order'])} functions in {ns} slots ({fa} always run), {P['ntg']} trigger groups ({ta} always); "
            f"{len(P['tracked'])} tracked members in {P['area']} bytes, {len(P['SG'])} segments; "
            f"{len(P['mems'])} memories, {len(P['opaque'])} opaque; "
            f"scan act {'yes' if P['L']['eval_act'][1] is not None else 'no'}, "
            f"nba {'yes' if P['L']['eval_nba'][1] is not None else 'no'}")


def transform(md, dry=False):
    """Rewrite a Verilator --Mdir in place (between verilator and make). Returns a one-line
    summary; leaves the directory unchanged if the code is not recognised."""
    try:
        m = Model(md)
        P = m.plan()
        hb, cpp = m.header(P), m.cpp(P)
        R, V = m.R, m.V
        edits = collections.defaultdict(list)            # file -> [(start, end, before, after)]
        mt = {x: i for i, x in enumerate(P["mems"])}
        for fn in P["order"]:                            # memory writes set their flag
            F = m.F[fn]
            for x, y, W, cond in P["A"][fn][3]:
                ks = sorted(mt[z] for z in W if z in mt)
                if not ks:
                    continue
                if cond:
                    raise ValueError(f"memory written in a condition in {fn}")
                flag = " ".join(f"vlSelfRef.__VgMem[{k >> 6}] |= {1 << (k & 63):#x}ULL;" for k in ks)
                edits[F["file"]].append((F["bstart"] + x, F["bstart"] + y, "{ " + flag + " ", " }"))
        mk = os.path.join(md, f"{V}_classes.mk")
        mkt = open(mk).read()
        if "VM_CLASSES_FAST += \\\n" not in mkt:
            raise ValueError("unrecognised class list")
        pro = "auto& vlSelfRef = std::ref(*vlSelf).get();\n"
        heads = {}                                       # file -> [(function head, prototype put before it)]
        if m.new:
            hooks = m.hooks()
        else:
            hooks = [("eval", None)]
            b, lo = m.body("eval")
            ev = m.F["eval"]
            edits[ev["file"]].append((ev["bstart"] + lo, ev["bstart"] + lo,
                                      f"    if (vlSelfRef.__VgOn) {{\n        {R}___eval__ng(vlSelf);\n        return;\n"
                                      "    }\n    vlSelfRef.__VgReady = 0;\n", ""))
        for fn, stmt in hooks:
            F = m.F[fn]
            if stmt is not None:
                i = F["body"].find(pro)
                if i < 0:
                    raise ValueError(f"{fn}: unrecognised prologue")
                at = F["bstart"] + i + len(pro)
                edits[F["file"]].append((at, at, stmt, ""))
            heads.setdefault(F["file"], []).append((f"{F['ret']} {R}___{fn}({R}* vlSelf) {{\n",
                                                    f"void {R}___{fn}__ng({R}* vlSelf);\n\n"))
        new = {}
        for path, es in edits.items():
            txt = m.read(path)
            for x, y, pre, post in sorted(es, reverse=True, key=lambda e: (e[0], e[1])):
                txt = txt[:x] + pre + txt[x:y] + post + txt[y:]
            new[path] = txt
        for path, hs in heads.items():
            txt = new.get(path, m.read(path))
            for head, proto in hs:
                if txt.count(head) != 1:
                    raise ValueError("function head not found: " + head.strip())
                txt = txt.replace(head, proto + head, 1)
            new[path] = txt
        if m.new:                                        # every file that names a port
            for path in glob.glob(os.path.join(md, "*.cpp")) + glob.glob(os.path.join(md, "*.h")):
                if path not in new and path != m.hdr and "__VprimaryPorts" in open(path).read():
                    new[path] = m.read(path)
    except (ValueError, IndexError, KeyError) as e:
        return f"nbagate: skipped ({e})"
    if dry:
        return "nbagate: " + summary(P) + " (dry run)"
    for path, txt in new.items():
        open(path, "w").write(txt)
    open(m.hdr, "w").write(hb)
    open(os.path.join(md, f"{R}__nbagate.cpp"), "w").write(cpp)
    open(mk, "w").write(mkt.replace("VM_CLASSES_FAST += \\\n", f"VM_CLASSES_FAST += \\\n\t{R}__nbagate \\\n", 1))
    for g in glob.glob(os.path.join(md, "*.gch")):       # precompiled headers hold the old class
        os.remove(g)                                     # (make only rebuilds them from __pch.h)
    return "nbagate: " + summary(P)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(transform(sys.argv[1], dry="--dry" in sys.argv))
