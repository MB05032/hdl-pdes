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
    previous eval. Memories over BIGMEM bytes, and arrays over SMALLMEM bytes that are only
    written under a condition, are not compared as a whole: a statement that writes one marks
    their readers if it changes the element. A table with a single one, which Verilator makes to
    decode a value, stands for that value: the value is compared.
  * The tracked members are laid out by writer: members with the same set of writing
    functions are contiguous and 8-byte aligned, input ports first. A function's outputs
    are then a few runs of memory, saved and compared in 32-byte blocks.
  * The act and nba regions are scanned through a dirty bitmap in Verilator's call order;
    a dirty function runs if one of its triggers fired (the guard of its call). The
    triggers themselves are computed by Verilator's function, in every eval.
  * A partition evaluates several times per clock cycle, because the inputs arrive in phases
    and other partitions wait for outputs. gsplit.py says which outputs it publishes after
    which eval (`asks`), and an eval between two clock edges runs only the functions behind
    the inputs that those outputs, or the clocks, depend on. The others stay dirty, until an
    eval asks for what they write or clocked logic is about to run (`__VgAsk`, ng_owes).
  * The bookkeeping only pays for functions that are often idle. So the model measures
    itself: now and then (64 evals of 8,192, later of 65,536) every function is gated,
    counted and timed. From that, the functions that ran in nearly every eval they were
    triggered in become hot: they always run, and what only hot functions read is neither
    saved nor compared. The share of evals that makes a function hot is the one with the
    least total time. If even that takes longer than Verilator's own code, which runs
    everything, the model goes back to that code until the next sample. Both are timed by
    turns, 128 evals each, and older times count less and less. Evals that other partitions
    wait for count twice, because only the gate can put off what these do not need. Where most
    logic rests, Verilator's own code takes many times as long, and all partitions wait for the
    one that tries it. So the longer the gate has been clearly better, the longer the model does
    without a comparison (on Earl Grey the comparisons had taken 10% of the time). Busy logic
    costs what it costs in Verilator, idle logic nothing, and both kinds can share a partition.

Exactness: a skipped function's inputs equal those of its last run and its outputs hold
what that run wrote, so running it would change nothing. A function that is put off runs
before anything reads what it writes. A function that calls anything
not known to be pure (system tasks, DPI, time, random) runs whenever triggered; one that
reads a member written outside the gated functions likewise. Going back to Verilator's code,
the gate settles the changed inputs once more: Verilator finds them by comparing with their
values at its own last eval, and would miss one that has that value again. Code that is not
recognised leaves the model unchanged.

If gsplit.py knows how often the signals change (a partition spec with "rates", as written by
tools/autosplit.py), tools/regroup.py first cuts Verilator's functions, which mix the logic of
all instances, into functions by activity and instance. The gate then skips idle logic also
where it shares a partition with busy logic.

Verilator versions: 5.032, and 5.050 and later. The gate is entered from `eval_step` and runs a
loop of its own (the logic behind changed inputs, the act region, the nba region until no trigger
fires), or returns and lets Verilator's loop run. The ports, which 5.050 and later put in a
struct __VprimaryPorts, are made plain root members, and the model must be verilated with
-fno-inline-cfuncs, which gsplit.py adds.

All gate state (dirty bits, the port copy, memory flags) is in the root object, so a
checkpoint (memcpy of the root) carries it, and partitions sharing a class keep their own.
The original evaluation code stays: `__VgOn` selects the path per instance (0 the original
code, 1 the default described above, 2 every function hot, 3 none hot, without sampling, 4 like
1 but never back to the original code, 5 a test that changes between all of these every few
evals), and switching it on marks everything dirty.

With HDLPDES_GATECHECK=1 at the time of the build, the model compares all of the design's variables with what Verilator's
code makes of the same moment, after every gated eval, and stops at the first difference (slow; for tests).

  tools/nbagate.py OBJ_DIR [--dry]     transform a Verilator --Mdir, or report only
"""
import bisect
import collections
import glob
import json
import os
import re
import sys

import verilator_ref  # noqa: E402
VINC = verilator_ref.vinfo()[1]
MARK = "// hdlpdes nbagate"
BIGMEM = 2048                    # members larger than this (bytes) are memories: writes set a flag
SMALLMEM = 64                    # and so are arrays larger than this that are only written under a condition
MAXSTACK = 1 << 18               # largest saved write set of one function (bytes)
SPLITSRC = 600000                # size of the generated source files
CHECK = os.environ.get("HDLPDES_GATECHECK") == "1"       # build models that check every gated eval, see CHECKS
QUIET = float(os.environ.get("HDLPDES_QUIET", 0.1))   # changes per cycle of all the outputs of a function that are compared at once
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
ONEHOT = re.compile(r"\b__Vdfg_BinToOneHot_(?:Tab|Pre)_")
CLEAR = re.compile(r"vlSelfRef\.(__Vdfg_BinToOneHot_Tab_\w+)\[vlSelfRef\.(__Vdfg_BinToOneHot_Pre_\w+)\]=0U;")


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


def writes_args(t):
    "Whether a piece of code calls a helper of Verilator that writes through an argument (or one that is not known)."
    return any(OUT.get(x) is None or OUT[x] for x in re.findall(r"\b(VL_\w+)\(", t))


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
    m = re.match(r"(do|while|for)\s*(?=[({])", s)
    if m:                                               # a loop: whatever its parts read and write, in any order
        s += "" if s.endswith("}") else ";"
        src, i, lv = Src(s), m.end(), []
        e = src.match(i)
        if m.group(1) == "do":
            src.leaves(i, e + 1, True, lv)
            rd(s[e + 1:])
        else:
            for x in s[i + 1:e].split(";") if m.group(1) == "for" else ():
                r, _, w = effects(x)
                R += r
                W |= w
            rd(s[i:e + 1])
            for x, y in src.statements(e + 1, len(s)):
                src.leaves(x, y, True, lv)
        for x, y, _, _ in lv:
            r, _, w = effects(s[x:y])
            R += r
            W |= w
        return [(x, None) for x, _ in R], [], W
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


WTOK = re.compile(r"vlSelfRef\.\w+|[-+*/%&|^~<>=!?]+")
LOGIC = 0.6                      # TSC cycles per variable or operator (for the choice of hot functions)


def weight(t):
    "Size of a piece of code: variables and operators."
    return len(WTOK.findall(re.sub(r"/\*.*?\*/", "", t, flags=re.S)))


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
        self.regrouped, self.replaced = {}, set()        # per region the regrouped calls and their guards; the functions they replace
        self.busy = set()                                # regrouped functions that run in nearly every cycle
        self.twins = set()                               # regrouped nba functions the ico region has a copy of
        self.asks = None                                 # output ports to settle in the evals of the phases (see transform)
        self.parts = {}                                  # regrouped ico functions: (reads, writes, keeps a value) of their statements
        self.lazy = {}                                   # ... the variables whose changes in the nba region they have to hear about
        self.rates = {}                                  # changes per cycle of the members, as far as known
        self.cuts = []                                   # variables that close loops of the logic behind the input ports (see check)
        self.loop = {}                                   # {trigger word: mask} of the triggers after a clock edge that such variables are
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
            if "eval_sample" not in self.F:              # (without clocked logic there is no nba region)
                raise ValueError("no eval_sample")
            if any("Inlined CFunc" in self.F[f]["body"] for f in self.regfn.values() if f in self.F):
                raise ValueError("generated functions inlined (verilate with -fno-inline-cfuncs)")
        else:
            self.regfn = {r: r for r in REGIONS}
            for need in ("eval", "eval_act", "eval_nba", "eval_triggers__act", "eval_phase__act", "eval_phase__nba"):
                if need not in self.F:
                    raise ValueError("no " + need)
        self.actfn = "eval_act" if self.new else "eval_phase__act"   # act triggers, into the nba triggers; act logic
        self.tabs = self.onehot()
        if "__Vm_threadPoolp" in self.F.get(self.regfn["eval_nba"], {"body": ""})["body"] or "__Vm_mtaskstate" in self.h or \
                "threadPoolp" in self.h:
            raise ValueError("multithreaded model")

    def onehot(self):
        """{table: the member that says where its one is}: Verilator (5.050+) looks a value up in a table if it is compared
        with many constants, and keeps the table with `tab[pre] = 0; tab[x] = 1; pre = x;`."""
        out, bad = {}, set()
        for fn, f in self.F.items():
            b = f["body"]
            if not ONEHOT.search(b):
                continue
            lv, src = [], Src(b)
            for x, y in src.statements(0, len(b)):
                src.leaves(x, y, False, lv)
            st = [re.sub(r"/\*.*?\*/|\s+", "", b[x:y], flags=re.S) for x, y, _, _ in lv]
            i = 0
            while i < len(st):
                m = CLEAR.fullmatch(st[i])
                if m and i + 2 < len(st) and out.get(m.group(1), m.group(2)) == m.group(2):
                    t, p = f"vlSelfRef.{m.group(1)}[", f"vlSelfRef.{m.group(2)}="
                    if st[i + 1].startswith(t) and st[i + 1].endswith("]=1U;") and st[i + 2] == p + st[i + 1][len(t):-5] + ";" and \
                            not (lv[i][2] or lv[i + 1][2] or lv[i + 2][2]):
                        out[m.group(1)] = m.group(2)
                        i += 3
                        continue
                bad |= effects(st[i])[2]                 # (written in some other way)
                i += 1
        pre = collections.Counter(out.values())
        return {t: p for t, p in out.items() if t not in bad and p not in bad and pre[p] == 1}

    def effects(self, s):
        """As effects(). A table with a single one is the same as the value it decodes; the old value, whose one is cleared
        first, is no input."""
        if self.tabs and ONEHOT.search(s):
            m = CLEAR.fullmatch(re.sub(r"\s+", "", s))
            if m and self.tabs.get(m.group(1)) == m.group(2):
                return [], [], {m.group(2)}
            R, K, W = effects(s)
            return [(self.tabs[x], None) if x in self.tabs else (x, i) for x, i in R], [(x, i) for x, i in K if x not in self.tabs], \
                {self.tabs.get(x, x) for x in W}
        return effects(s)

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
            if s == "union {":
                raise ValueError("a memory that is assigned in a long loop: Verilator queues the assignments")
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
        is_condition, guarded) of the leaf statements])"""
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
            R_, K, W = self.effects(b[x:y])
            for m, i in R_:
                if m not in killed and not (i and i in kw[m]):
                    ue.add(m)
            wr |= W
            wl.append((x, y, W, cond, guarded))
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
        for r, (calls, guards) in self.regrouped.items():   # logic cut into other functions (tools/regroup.py)
            out[r][:2] = calls, guards if r == "eval_nba" else None
        return out

    def check(self):
        """The gate runs a whole eval by itself: inputs settle, then clock edges and their logic until nothing triggers.
        Anything else in Verilator's evaluation loop is not supported."""
        if self.new:
            for fn in ("eval_sample", "eval_inact", "eval_obs", "eval_react", "eval_postponed"):
                if not self.idle(fn):
                    raise ValueError(f"logic in {fn}")
        fn = "eval_triggers_vec__ico" if self.new else "eval_triggers__ico"
        if fn in self.F:
            # Triggers other than input ports: Verilator has cut a combinational loop (mostly one that single bits do not
            # close) at this variable, and repeats the logic behind the input ports until the variable stays the same.
            b = self.F[fn]["body"]
            for x in sorted({q for q in MEMB.findall(b) if not re.match(r"__V(ico|trig|act|dly)", q)}):
                if x not in self.mem or self.mem[x]["port"] != "IN":
                    if x not in self.mem or not self.mem[x]["size"] or not re.search(r"__Vtrigprevexpr_\w*" + x + r"__\d+\b", b):
                        raise ValueError("inputs settle in a loop through " + x)
                    self.cuts.append(self.tabs.get(x, x))
        t = "".join(open(f).read() for f in sorted(glob.glob(os.path.join(self.md, self.R + "__*.cpp"))))
        m = re.search(r"^\w[^\n]*___dump_triggers__act\([^;{]*\) \{\n.*?^\}\n", t, re.S | re.M)
        for n, e in re.findall(r"trigger index (\d+) is active: @\((.*?)\)\\n", m.group(0)) if m else ():
            if all(x.strip().startswith("[hybrid] ") for x in e.split(" or ")):
                self.loop[int(n) // 64] = self.loop.get(int(n) // 64, 0) | 1 << int(n) % 64

    def always(self, L):
        """The variables that have to be settled in every eval: what the code outside the gated functions reads (the clocks)."""
        gated, out = {fn for r in REGIONS for fn in L[r][0]} | self.replaced, set()
        for fn, f in self.F.items():
            if fn not in gated and fn not in self.regfn.values() and not re.fullmatch(r"eval_(body__)?(ico|act|nba)(__\d+)?", fn):
                out |= {self.tabs.get(x, x) for x in MEMB.findall(f["body"])}
        return (out | set(self.cuts)) & set(self.mem)

    def phased(self, L):
        """Whether evals may put off logic (with logic in the act region they settle everything, unless that only repeats
        combinational loops)."""
        calls, guards, _ = L["eval_act"]
        return bool(self.asks and L["eval_ico"][0] and (not calls or guards and not any(m & ~self.loop.get(w, 0) for g in guards for w, m in g)))

    def cone(self, L, A, ports, must):
        """The functions of the ico region that have to run so that these output ports are settled, and the triggers."""
        need, out = set(ports) | must, set()
        for fn in reversed(L["eval_ico"][0]):
            ue, wr, bad, _ = A[fn]
            parts = self.parts.get(fn) or [(ue, wr, True)]
            got = [bool(bad) or not w.isdisjoint(need) for _, w, _ in parts]
            if not any(got):
                continue
            out.add(fn)
            while True:                                  # (what keeps a value must not run while its inputs are not settled)
                for (r, _, keeps), g in zip(parts, got):
                    if g or keeps:
                        need |= r
                now = [g or not w.isdisjoint(need) for g, (_, w, _) in zip(got, parts)]
                if now == got:
                    break
                got = now
        return out

    def idle(self, fn):
        """Whether a scheduling function does nothing: no statement but `return 0`."""
        if fn not in self.F:
            return False
        b, lo = self.body(fn)
        return re.sub(r"\s+", "", b[lo:]) in ("", "return(0U);")

    # --------------------------------------------------------------------- plan
    def plan(self, rates=False):
        """What the gate needs to know. rates: also list every written member, to count its changes (trace builds)."""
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
        nslot = max(64, nxt)
        A = {fn: self.analyse(fn) for fn in order}
        fi = {fn: i for i, fn in enumerate(order)}

        def slots_of(fis):
            return {n for i in fis for n in fslots[order[i]]}
        # members written outside the gated functions: their readers always run
        volatile = set()
        for fn, f in self.F.items():
            if fn in fi or fn in self.replaced or fn in ("eval_ico", "eval_act", "eval_nba") or \
                    fn in self.regfn.values() or re.fullmatch(r"eval_(body__)?(ico|act|nba)__\d+", fn):
                continue
            volatile |= {self.tabs.get(x, x) for x in rough_writes(f["body"])}
        readers, writers = collections.defaultdict(set), collections.defaultdict(set)   # slots; function indices
        for fn in order:
            ue, wr, bad, wl = A[fn]
            for x in ue:
                readers[x].update(fslots[fn])
            for x in wr:
                writers[x].add(fi[fn])
        for fn, xs in self.lazy.items():                 # (-1 - slot: hears of changes in the act and nba regions)
            for x in xs:
                readers[x].update(-1 - n for n in fslots[fn])
        ins = {x for x, v in self.mem.items() if v["port"] == "IN"}
        for x in ins:
            if writers.get(x):
                raise ValueError("an input port is written by the model: " + x)
        falways = {fn for fn in order if A[fn][2] or A[fn][0] & volatile}
        size = {x: v["size"] for x, v in self.mem.items()}
        plain = set()                                    # arrays some statement writes unconditionally
        for fn in order:
            for x, y, W, cond, guarded in A[fn][3]:
                if not guarded:
                    plain |= W

        def flagged(x):
            return size[x] and (size[x][0] > BIGMEM or size[x][0] > SMALLMEM and x not in plain and
                                "VlUnpacked<" in self.mem[x]["line"])
        live = {x for x in writers if readers.get(x) and x not in volatile}
        mems = {x for x in live if flagged(x)}
        opaque = {x for x in live if not size[x]}
        tracked = set()
        for x in set(writers) | ins:
            if x in volatile or not size[x] or flagged(x):
                continue
            if rates or readers.get(x) or (len(writers.get(x, ())) > 1 and self.mem[x]["port"] == "OUT"):
                tracked.add(x)
        if not tracked:
            raise ValueError("nothing to track")
        # Layout: input ports first, then the members by writers, class and readers. The class of an output group depends
        # on who has to hear about a change (the readers and the other writers) and how often the variable changes:
        #   0 quiet functions, rarely (compared all at once), 1 quiet functions, 2 busy functions only (they run anyway,
        #   unless the design idles), 3 nobody (rates only)
        busy = slots_of(fi[fn] for fn in self.busy if fn in fi)
        sig, quiet = collections.defaultdict(list), collections.Counter()

        # When an eval ends, all combinational logic has settled. The logic behind the input ports (ico region) then has to run
        # only for what changes before it runs, which is input ports and what that region itself writes, in its order. (Verilator
        # relies on the same: it runs that logic if an input port has changed, not if a register has.)
        icos = {}                                        # per function called there: its last slot of that region
        for n, fn in zip(slots["eval_ico"], L["eval_ico"][0]):
            icos[fi[fn]] = n

        # That does not hold for a variable that has several values in one pass (one of a procedural block that is used in
        # between, or that several functions write): what works with an earlier value has to run again after a later one,
        # also after one that the copy of this logic in the nba region has left there.
        several = {}                                     # -> the last slot of the ico region that writes it
        for x, ws in writers.items():
            at = sorted(icos[i] for i in ws if i in icos)
            if len(at) > 1 or at and any(0 <= n < at[0] for n in readers.get(x, ())):
                several[x] = at[-1]

        # A variable that closes a loop: what reads it before it is written has to run again until it stays the same.
        loops = [x for x in self.cuts if any(0 <= n <= max((icos[i] for i in writers.get(x, ()) if i in icos), default=-1) for n in readers.get(x, ()))]
        several.update((x, max(icos[i] for i in writers[x] if i in icos)) for x in loops)

        # The nba functions that repeat logic of the ico region in turn need not know what changed in that region. Logic that
        # was taken out of the nba region because the ico region has it (Model.lazy) hears of the changes there.
        twins, nico = slots_of(fi[fn] for fn in self.twins), len(slots["eval_ico"])
        later = {i for i, fn in enumerate(order) if max(fslots[fn]) >= nico}     # (Verilator calls the same function in both regions if it can)

        def hears(ws, rs, i, last):
            """Who has to know that function i changed a member with the writers ws and the readers rs (last: from `several`, or -1)."""
            d, out = rs | slots_of(ws - {i}), set()
            if i in icos:
                out |= {n for n in d if n >= 0 and (last >= 0 or n > icos[i])} - twins
            if i in later:
                out |= {n for n in d if n >= nico or 0 <= n < last} | {-1 - n for n in rs if n < 0}
            return out

        def behind(x):
            """The slots of the ico region that may have to run again when x has changed. What reads a variable with several
            values has to run together with all that writes it."""
            todo, got = [n for n in readers[x] if 0 <= n < nico], set()
            while todo:
                n = todo.pop()
                if n in got:
                    continue
                got.add(n)
                i = fi[L["eval_ico"][0][n]]
                for y in A[order[i]][1]:
                    todo += [q for q in hears(writers[y], readers.get(y, set()), i, several.get(y, -1)) if 0 <= q < nico]
                for y in (A[order[i]][0] | A[order[i]][1]) & several.keys():
                    todo += [icos[j] for j in writers[y] if j in icos]
            return got
        LOOPS = [(x, [(w, sum(1 << (n - 64 * w) for n in ns if n // 64 == w)) for w in sorted({n // 64 for n in ns})])
                 for x, ns in ((x, behind(x)) for x in loops)]
        for x in sorted(tracked - ins, key=lambda x: (self.rates.get(x, 0.0), x)):
            ws, rs = writers[x], readers.get(x, set())
            d = set().union(*(hears(ws, rs, i, several.get(x, -1)) for i in ws))
            c = 3 if not d else 2 if not d - busy else 1
            if c == 1 and len(ws) == 1:                  # as long as they change in few runs together
                quiet[min(ws)] += self.rates.get(x, 0.0)
                c = quiet[min(ws)] > QUIET
            sig[(tuple(sorted(ws)), int(c), tuple(sorted(rs)), several.get(x, -1))].append(x)
        if ins & tracked:
            sig[((-1,), 0, (), -1)] = sorted(ins & tracked)
        # A run of members with the same key is a list of anonymous structs of at most 64 members, sorted by alignment.
        lay, off, groups, last = {}, 0, [], None
        for gi, k in enumerate(sorted(sig, key=lambda k: (k[0], k[1], -max(size[x][1] for x in sig[k]), k[2], k[3]))):
            xs = sorted(sig[k], key=lambda x: (-size[x][1], -size[x][0], sorted(readers.get(x, ())) if x in ins else 0, x))
            chunks = [xs[i:i + 64] for i in range(0, len(xs), 64)]
            g0, als = None, []
            for ci, ch in enumerate(chunks):
                al = 64 if gi == 0 and ci == 0 else 32 if gi == 1 and ci == 0 else 8 if k[0] != last else size[ch[0]][1]
                als.append(al)
                off = (off + al - 1) // al * al
                g0 = off if g0 is None else g0
                for x in ch:
                    off = (off + size[x][1] - 1) // size[x][1] * size[x][1]
                    lay[x] = off
                    off += size[x][0]
                al = max(al, size[ch[0]][1])
                off = (off + al - 1) // al * al          # (the size of a struct is a multiple of its alignment)
            last = k[0]
            groups.append((k, g0, off, chunks, als))
        inputs = groups[0][0][0] == (-1,)
        inb = 0 if not inputs else (groups[0][2] + 31) // 32 * 32
        # dependents: (word of the dirty bitmap, mask) lists, shared
        DL, dlix = [], {}

        def deps(ns):
            byw = collections.defaultdict(int)
            for n in ns:
                byw[n // 64] |= 1 << (n % 64)
            key = tuple(sorted(byw.items()))
            if key and key not in dlix:
                dlix[key] = (len(DL), len(DL) + len(key))
                DL.extend(key)
            return dlix.get(key, (0, 0))
        # input ports: per 8-byte word (mask of the bytes, readers)
        word = collections.defaultdict(list)
        for x in ins & tracked:
            o, n = lay[x], size[x][0]
            d = deps({n for n in readers.get(x, ()) if n >= 0} - twins)
            for w in range(o // 8, (o + n - 1) // 8 + 1):
                lo_, hi_ = max(o - 8 * w, 0), min(o + n - 8 * w, 8)
                word[w].append(((((1 << (8 * (hi_ - lo_))) - 1) << (8 * lo_)), d))
        WI, MK = [], []
        for w in range(inb // 8 + 1):
            WI.append(len(MK))
            by = {}
            for msk, d in word.get(w, ()):
                if d[1] > d[0]:
                    by[d] = by.get(d, 0) | msk
            MK += [(m, d[0], d[1]) for d, m in sorted(by.items())]
        # outputs of every function: per class the groups with the same dependents
        cls_of = collections.defaultdict(list)
        for g in groups:
            if g[0][0] != (-1,):
                for i in g[0][0]:
                    cls_of[i].append(g)
        OG, MW, after = {}, {}, {}
        for i, fn in enumerate(order):
            by = [collections.defaultdict(list) for _ in range(4)]
            for (ws, c, rs, last), g0, g1, ch, _ in cls_of[i]:
                d = frozenset(hears(set(ws), set(rs), i, last))
                if d or rates:
                    by[c][d].append((g0, g1, [x for c_ in ch for x in c_]))
            OG[fn] = [(deps(frozenset().union(*by[c])), [(deps(d), sorted(rs)) for d, rs in sorted(by[c].items(), key=lambda q: q[1][0][0])])
                      for c in range(4)]
            MW[fn] = {x: deps(hears(writers[x], readers[x], i, several.get(x, -1))) for x in A[fn][1] & mems}
            xr = set()
            for x in A[fn][1] & opaque:
                xr |= hears(writers[x], readers[x], i, several.get(x, -1))
            after[fn] = deps(xr)
        for x in ins:                                    # (a clock is an input port that changes at every edge)
            readers.setdefault(x, set())
        GU = {}                                          # region -> {guard: {word: mask of the slots under it}}
        for r in ("eval_act", "eval_nba"):
            calls, guards, _ = L[r]
            if guards is not None:
                GU[r] = {}
                for n, g in zip(slots[r], guards):
                    d = GU[r].setdefault(tuple(g), collections.defaultdict(int))
                    d[n // 64] |= 1 << (n % 64)
        # What an eval has to run of the ico region: everything, or what a set of output ports needs (`asks`: for the evals of
        # the phases, then for the ports that are published after the other evals)
        ni = rng["eval_ico"][1]
        masks = [slots_of(range(len(order))) & set(range(nico))]
        if self.phased(L):
            must = self.always(L)
            masks += [slots_of(fi[fn] for fn in self.cone(L, A, ps, must)) for ps in self.asks["comb"] + [self.asks["edge"]]]
        ASK = [sum(1 << (n - 64 * w) for n in m if n // 64 == w) for m in masks for w in range(ni)]
        lz = slots_of(fi[fn] for fn in self.lazy)
        LZ = [sum(1 << (n - 64 * w) for n in lz if n // 64 == w) for w in range(ni)]
        return dict(ni=ni, ASK=ASK, LZ=LZ, LOOPS=LOOPS, est={fn: round(LOGIC * weight(self.F[fn]["body"])) for fn in order}, L=L, order=order, slots=slots, fslots=fslots, rng=rng, NW=nslot // 64, A=A, groups=groups, lay=lay, area=off,
                    DL=DL, WI=WI, MK=MK, OG=OG, MW=MW, after=after, GU=GU, falways=falways, inb=inb, tracked=tracked, mems=mems,
                    opaque=opaque, nslot=nslot, several=several, rates=sorted(tracked) if rates else [])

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
        G = [f"    {MARK}: tracked members by writers and readers (input ports first)"]
        for k, g0, g1, chunks, als in P["groups"]:
            for ch, al in zip(chunks, als):
                G.append("    struct {")
                for j, x in enumerate(ch):
                    G.append("        " + (f"alignas({al}) " if j == 0 else "") + self.mem[x]["line"].strip())
                G.append("    };")
        n, nw = P["nslot"], P["NW"]
        G += [f"    {MARK}: gate state",
              "    alignas(32) char __VgPad[32];",
              f"    alignas(32) char __VgShadow[{max(32, P['inb'])}];     // the input ports at the last eval",
              f"    uint64_t __VgDirty[{nw}];",
              f"    uint64_t __VgHot[{nw}];",
              f"    uint64_t __VgNeed[{n}];",
              "    uint32_t __VgWin = 1;",
              "    CData __VgOn = 1;                    // 0 off, 1 adaptive, 2 all hot, 3 none hot, 4 adaptive but always gated, 5 a test",
              "    CData __VgGo = 0;                    // evals are gated now",
              "    CData __VgPhase = 0;",
              "    CData __VgFresh = 0;                 // the last eval was not gated",
              "    CData __VgLast = 0;                  // the last eval was gated, the next one is not",
              "    CData __VgAsk = 0;                   // what the next eval has to settle: 0 everything, else see NG_ASK",
              "    CData __VgOpen = 0;                  // logic behind the inputs has been put off: 1 what follows registers, 2 any",
              "    CData __VgPlain = 0;",
              "    CData __VgStat = 0;",
              "    CData __VgTime = 0;                  // 1: time every function, 2: record in __VgTr which ones run",
              "    CData __VgTry = 0;",
              "    CData __VgRest = 0;                  // samples without a comparison with Verilator's own code ...",
              "    CData __VgSkip = 0;                  // ... and those that are left",
              "    uint32_t __VgPer = 0;",
              "    uint64_t __VgHash = 0, __VgT0 = 0, __VgIn = 0;",
              "    uint64_t __VgTt[2] = {};",
              "    uint64_t __VgRuns = 0;",
              "    uint64_t* __VgTr = nullptr;",
              f"    uint32_t __VgCnt[{3 * n}] = {{}};",
              f"    float __VgSum[{3 * n}] = {{}};",
              "    float __VgSmp = 0;",
              f"    uint64_t __VgAt[{n}] = {{}};",
              f"    uint32_t __VgAn[{n}] = {{}};",
              "    uint32_t __VgAe = 0;"]
        if P["rates"]:
            G += ["    CData __VgRt = 0;                    // count the changes of every member",
                  f"    uint32_t __VgCh[{len(P['rates'])}] = {{}};",
                  f"    static constexpr size_t __VgArea = {P['area']};   // bytes of tracked members",
                  f"    char* __VgPorts() {{ return (char*)&{P['groups'][0][3][0][0]}; }}   // they start with the input ports, as many bytes as __VgShadow"]
        if not txt.startswith(self.head):
            raise ValueError("unrecognised root header")
        return self.h[:a] + self.head + "\n".join(G) + "\n" + txt[len(self.head):] + self.h[b:]

    def marks(self, P, d):
        "Statements that mark the dependents d dirty."
        return " ".join(f"vlSelfRef.__VgDirty[{w}] |= {m:#x}ULL;" for w, m in P["DL"][d[0]:d[1]])

    def around(self, P, fn, s, ks):
        """What goes before and after the statement s, which writes the memories ks, to mark their readers: if s assigns
        one element, only if that changes."""
        mk = " ".join(self.marks(P, P["MW"][fn][z]) for z in ks)
        q = _top_assign(s)
        m = re.match(r"\s*vlSelfRef\.(\w+)\s*(\[.*\])\s*$", s[:q[0]], re.S) if q and q[1] == "=" else None
        if m and [m.group(1)] == list(ks):
            t = re.sub(r"/\*.*?\*/|::|\s+", "", self.ctext(m.group(1)))
            i, n = 0, 0
            a = m.group(2)
            while i < len(a):                            # (the number of indices)
                if a[i] != "[":
                    return "{ " + mk + " ", " }"
                i, n = Src(a).match(i) + 1, n + 1
                while i < len(a) and a[i].isspace():
                    i += 1
            for _ in range(n):
                u = re.fullmatch(r"VlUnpacked<(.*),\d+>", t)
                t = u.group(1) if u else "EData" if re.fullmatch(r"VlWide<\d+>", t) else ""
            c = ctype(t) if t else None
            if c and c[0] <= SMALLMEM:
                return (f"{{ auto& vgr = {s[:q[0]].strip()}; const auto vgo = vgr; ",
                        f" if (VL_UNLIKELY(std::memcmp(&vgo, &vgr, sizeof(vgo)))) {{ {mk} }} }}")
        return "{ " + mk + " ", " }"

    def wrapper(self, P, fn):
        """The function a gated eval calls for fn: it saves the outputs somebody may have to be told about, runs fn, and
        marks the dependents of what changed."""
        R, f = self.R, P["fslots"][fn][0]
        dec, sv, cm, rt, buf, n, ix = [], [], [], [], 0, 0, {x: i for i, x in enumerate(P["rates"])}
        for c, (_, gs) in enumerate(P["OG"][fn]):
            if not gs:
                continue
            s_, c_, ws, a0, b0 = [], [], set(), min(r[0] for _, rs in gs for r in rs), max(r[1] for _, rs in gs for r in rs)
            if c == 0:                                   # (all in one place)
                buf = (buf + 31) // 32 * 32
                s_.append(f"ng_save<{b0 - a0}>(vgb + {buf}, vlSelf, {a0});")
            for d, rs in gs:
                e_ = []
                for a, b, xs in rs:
                    ts = [re.sub(r"/\*.*?\*/", "", self.ctext(x)).strip() for x in xs]
                    if c and len(xs) <= 2 and all(re.fullmatch(r"(?:::)?[CSIQE]Data", t) for t in ts):
                        for x, t in zip(xs, ts):
                            dec.append(f"{t} vgo{n};")
                            s_.append(f"vgo{n} = vlSelfRef.{x};")
                            e_.append(f"uint64_t(vgo{n} ^ vlSelfRef.{x})")
                            if x in ix:
                                rt.append(f"vlSelfRef.__VgCh[{ix[x]}] += vgo{n} != vlSelfRef.{x};")
                            n += 1
                        continue
                    if c == 0:
                        at = buf + a - a0
                    else:
                        at = buf = (buf + 31) // 32 * 32 if b - a >= 32 else buf
                        s_.append(f"ng_save<{b - a}>(vgb + {at}, vlSelf, {a});")
                        buf += b - a
                    e_.append(f"ng_diff<{b - a}>(vgb + {at}, vlSelf, {a})")
                    for x in xs:
                        if x in ix:
                            rt.append(f"vlSelfRef.__VgCh[{ix[x]}] += ng_diff<{self.mem[x]['size'][0]}>(vgb + {at + P['lay'][x] - a}, vlSelf, {P['lay'][x]}) != 0;")
                dl = P["DL"][d[0]:d[1]]
                if dl:
                    ws |= {w for w, _ in dl}
                    c_.append("{ const uint64_t vgc = -uint64_t((" + " | ".join(e_) + ") != 0); " + " ".join(f"vgm{w} |= vgc & {m:#x}ULL;" for w, m in dl) + " }")
            sv.append((f"vgn & {1 << c}", s_))
            if ws:
                cm.append((f"vgn & {1 << c}" + (f" && VL_UNLIKELY(ng_diff<{b0 - a0}>(vgb + {buf}, vlSelf, {a0}))" if c == 0 else ""),
                           ["uint64_t " + ", ".join(f"vgm{w} = 0" for w in sorted(ws)) + ";"] + c_ + [f"vlSelfRef.__VgDirty[{w}] |= vgm{w};" for w in sorted(ws)]))
            if c == 0:
                buf += b0 - a0
        if buf > MAXSTACK:
            raise ValueError(f"{fn} writes {buf} tracked bytes")
        pro = "    auto& vlSelfRef = std::ref(*vlSelf).get();\n"
        head, body = pro, f"    {R}___{fn}(vlSelf);\n"
        if self.F[fn].get("inline"):
            b = self.F[fn]["body"]
            i = b.index(pro) + len(pro)
            head, body = b[:i], b[i:]
            ed = []
            for x, y, W, cond, guarded in P["A"][fn][3]:
                ks = sorted(W & set(P["MW"][fn]))
                if ks:
                    if cond:
                        raise ValueError(f"memory written in a condition in {fn}")
                    ed.append((x, y, *self.around(P, fn, b[x:y], ks)))
            for x, y, pre, post in sorted(ed, reverse=True):
                body = body[:x - i] + pre + body[x - i:y - i] + post + body[y - i:]
        need = f"vlSelfRef.__VgNeed[{f}]" + (" | -(uint64_t)vlSelfRef.__VgRt" if P["rates"] else "")
        clr = " ".join(f"vlSelfRef.__VgDirty[{w}] &= {~m & (1 << 64) - 1:#x}ULL;" for w, m in sorted(self.slotmask(P, fn).items()))
        return (f"void {R}___ng_f{f}({R}* vlSelf) {{\n{head}" +
                (f"    const uint64_t vgn = {need};\n" if sv else "") +
                (f"    alignas(32) char vgb[{buf}];\n" if buf else "") +
                (("    " + " ".join(dec) + "\n") if dec else "") + "".join(self.block(c, q) for c, q in sv) +
                f"    {clr}\n    const uint64_t vgt = ng_t0(vlSelf);\n{body}    if (VL_UNLIKELY(vgt)) {R}___ng_t1(vlSelf, {f}, vgt);\n" +
                "".join(self.block(c, q) for c, q in cm) + (f"    {self.marks(P, P['after'][fn])}\n" if P["after"][fn][1] > P["after"][fn][0] else "") +
                ("    if (vlSelfRef.__VgRt) {\n" + "".join(f"        {s}\n" for s in rt) + "    }\n" if rt else "") + "}\n")

    @staticmethod
    def block(c, stmts):
        "Statements under a condition."
        return f"    if ({c}) {{\n" + "".join(f"        {s}\n" for s in stmts) + "    }\n"

    def ctext(self, x):
        """C++ type of a member."""
        v = self.mem[x]
        m = PORT.match(v["line"].strip().rstrip(";"))
        if m:
            return f"VlWide<{m.group(6)}>" if m.group(2) == "W" else PTYPE[m.group(2)]
        return re.fullmatch(r"(.*?)\s*\w+\s*;", v["line"].strip()).group(1)

    @staticmethod
    def slotmask(P, fn):
        d = collections.defaultdict(int)
        for n in P["fslots"][fn]:
            d[n // 64] |= 1 << (n % 64)
        return d

    @staticmethod
    def gcost(P, c, gs):
        """Estimated TSC cycles to save and compare the output groups of a class."""
        if c == 0:
            gs = [(None, [(min(r[0] for _, rs in gs for r in rs), max(r[1] for _, rs in gs for r in rs), [0] * 3)])] if gs else []
        return sum(3.0 + sum(2.0 * len(xs) if len(xs) <= 2 else 1.6 * ((b - a + 7) // 8) if b - a < 64 else 4.0 * ((b - a + 31) // 32) for a, b, xs in rs)
                   for _, rs in gs)

    def common(self, P):
        """The header of the gate's sources."""
        R, V = self.R, self.V
        first = P["groups"][0][3][0][0]
        L = [f"// {MARK[3:]}: shared parts of the change gate (generated by tools/nbagate.py)", "#pragma once",
             f'#include "{V}__pch.h"', f'#include "{R}.h"', "#include <cstddef>", "#include <cstdio>", "#include <cstring>", "#include <x86intrin.h>",
             '#pragma GCC diagnostic ignored "-Winvalid-offsetof"', '#pragma GCC diagnostic ignored "-Wmaybe-uninitialized"',
             f"constexpr size_t NG_BASE = offsetof({R}, {first});",
             'static_assert(NG_BASE % 64 == 0, "nbagate: tracked area alignment");']
        return "\n".join(L) + "\n" + COMMON.replace("Root", R) + f"void {R}___ng_t1({R}* r, uint32_t f, uint64_t t0);\n"

    def sources(self, P):
        """{file: text} of the generated sources: the wrappers (in several files, for parallel builds), the gate itself."""
        R, V = self.R, self.V
        out = {f"{R}__ng.h": self.common(P)}
        order = P["order"]
        parts, n = [[]], 0
        for fn in order:
            w = self.wrapper(P, fn)
            if n + len(w) > SPLITSRC and parts[-1]:
                parts.append([])
                n = 0
            parts[-1].append((fn, w))
            n += len(w)
        for k, q in enumerate(parts):
            t = "".join(w for _, w in q)
            pool = sorted({x for x in re.findall(r"\b(" + re.escape(V) + r"__ConstPool__\w+)", t)})
            out[f"{R}__ngf{k}.cpp"] = (f"// {MARK[3:]}: gated logic functions (generated by tools/nbagate.py)\n#include \"{R}__ng.h\"\n" +
                                       "".join(self.pool[x] + "\n" for x in pool if x in self.pool) +
                                       "".join(f"void {R}___{fn}({R}* vlSelf);\n" for fn, _ in q if not self.F[fn].get("inline")) + "\n" + t)
        valid, alw = [0] * P["NW"], [0] * P["NW"]
        for fn in order:
            for w, m in self.slotmask(P, fn).items():
                valid[w] |= m
                if fn in P["falways"]:
                    alw[w] |= m
        N = P["nslot"]
        fnrow, OUTS, rep, length = {}, [], {}, {}
        for fn in order:
            a = len(OUTS)
            OUTS += [(d[0], d[1], self.gcost(P, c, gs)) for c, (d, gs) in enumerate(P["OG"][fn][:3])]
            for n in P["fslots"][fn]:
                fnrow[n] = f"{{&{R}___ng_f{P['fslots'][fn][0]}, {a}, {len(OUTS)}, {P['fslots'][fn][0]}}}"
                rep[n] = P["fslots"][fn][0]
            length.update((n, P["est"][fn]) for n in P["fslots"][fn])

        def arr(t, name, rows, empty):
            body = ",\n  ".join(", ".join(rows[i:i + 16]) for i in range(0, len(rows), 16))
            return f"const {t} {name}[] = {{" + (body or empty) + "};"
        first = P["groups"][0][3][0][0]
        C = [f"// {MARK[3:]}: change-gated evaluation (generated by tools/nbagate.py)", f'#include "{R}__ng.h"', "#include <algorithm>"]
        C += [f"void {R}___ng_f{P['fslots'][fn][0]}({R}* vlSelf);" for fn in order]
        C += [f"bool {R}___{self.actfn}({R}* vlSelf);", "namespace {", f"using Root = {R};"]
        for k, g0, g1, chunks, _ in P["groups"]:
            for ch in chunks:
                for x in dict.fromkeys((ch[0], ch[-1])):
                    C.append(f"static_assert(offsetof(Root, {x}) == NG_BASE + {P['lay'][x]}, \"nbagate: layout\");")
        C += [f"static_assert(offsetof(Root, __VgPad) >= NG_BASE + {P['area']}, \"nbagate: layout\");",
              "struct NgDep { uint64_t m; uint32_t w; };",
              "struct NgMask { uint64_t m; uint32_t d0, d1; };",
              "struct NgOut { uint32_t d0, d1; float cost; };",
              "struct NgFn { void (*fn)(Root*); uint32_t g0, g1, rep; };",
              arr("NgDep", "NG_DL", [f"{{{m:#x}ull, {w}}}" for w, m in P["DL"]], "{0, 0}"),
              arr("uint32_t", "NG_WI", [str(x) for x in P["WI"]], "0"),
              arr("NgMask", "NG_MK", [f"{{{m:#x}ull, {d0}, {d1}}}" for m, d0, d1 in P["MK"]], "{0, 0, 0}"),
              arr("NgOut", "NG_OUT", [f"{{{a}, {b}, {c:.1f}f}}" for a, b, c in OUTS], "{0, 0, 0}"),
              arr("NgFn", "NG_FN", [fnrow.get(n, f"{{nullptr, 0, 0, {n}}}") for n in range(N)], ""),
              arr("uint64_t", "NG_VALID", [f"{x:#x}ull" for x in valid], "0"),
              arr("uint64_t", "NG_ALWAYS", [f"{x:#x}ull" for x in alw], "0"),
              arr("uint32_t", "NG_LEN", [str(length.get(n, 0)) for n in range(N)], "0"),
              arr("uint64_t", "NG_ASK", [f"{x:#x}ull" for x in P["ASK"]], "0"),
              arr("uint64_t", "NG_LAZY", [f"{x:#x}ull" for x in P["LZ"]], "0"),
              f"constexpr uint32_t NG_NW = {P['NW']}, NG_IN4 = {P['inb'] // 32}, NG_NSLOT = {N}, NG_NI = {P['ni']}, NG_NASK = {len(P['ASK']) // max(1, P['ni'])};",
              f"constexpr CData NG_AFTER = {int(any(P['LZ']))};   // __VgOpen after clocked logic has run",
              f"constexpr bool NG_LOOPS = {'true' if self.loop else 'false'};   // some triggers are variables that close combinational loops", RUNTIME]
        C += [self.region_code(P, r) for r in REGIONS]
        if self.icos is not None:
            C += [self.checks(P)]
            C[2:2] = ["#include <cstdlib>", "#include <vector>", *([f"bool {R}___eval_ico({R}* vlSelf, CData firstIteration);", f"bool {R}___eval_act({R}* vlSelf);", f"bool {R}___eval_nba({R}* vlSelf);"] if self.new
                      else [f"void {R}___eval({R}* vlSelf);"])] + [f"void {R}___{fn}({R}* vlSelf);" for fn in dict.fromkeys(self.icos)]
        C += ["}  // namespace", self.entry(P), self._dump(P)]
        out[f"{R}__nbagate.cpp"] = "\n".join(C) + "\n"
        return out

    def region_code(self, P, r):
        """The gated version of a region: ng_ico, ng_act, ng_nba."""
        w0, w1 = P["rng"][r]
        n, nm = w1 - w0, "ng_" + r[5:]
        if n == 0:
            return f"inline void {nm}(Root*{', uint32_t' if r == 'eval_ico' else ''}) {{}}"
        if r in P["GU"]:
            tv = "vlSelf->__V" + r[5:] + "Triggered"
            w = "[%d]" if self.new else ".word(%d)"
            L = [f"void {nm}(Root* vlSelf) {{", f"    uint64_t on[{n}] = {{}};"]
            for g, ws in P["GU"][r].items():
                L.append("    if (" + " | ".join(f"({tv}{w % i} & {m:#x}ULL)" for i, m in g) + ") { " +
                         " ".join(f"on[{i - w0}] |= {m:#x}ULL;" for i, m in sorted(ws.items())) + " }")
            return "\n".join(L + [f"    ng_scan(vlSelf, on, {w0}, {n});", "}"])
        if r == "eval_ico" and P["LOOPS"]:               # again while a variable that closes a loop changes
            L = [f"void {nm}(Root* vlSelf, uint32_t ask) {{", "    auto& vlSelfRef = *vlSelf;", f"    uint64_t on[{n}];",
                 "    std::memcpy(on, NG_ASK + ask * NG_NI, sizeof on);", "    for (uint32_t i = 0;; i++) {"]
            L += [f"        const auto vgc{j} = vlSelfRef.{x};" for j, (x, _) in enumerate(P["LOOPS"])]
            L += [f"        ng_scan(vlSelf, on, {w0}, {n});", f"        uint64_t more[{n}] = {{}}, any = 0;"]
            L += [f"        if (std::memcmp(&vgc{j}, &vlSelfRef.{x}, sizeof vgc{j})) {{ " + " ".join(f"more[{w}] |= {m:#x}ULL;" for w, m in ws) + " }"
                  for j, (x, ws) in enumerate(P["LOOPS"])]
            L += [f"        for (uint32_t k = 0; k < {n}; k++) any |= on[k] = more[k] & NG_ASK[ask * NG_NI + k];", "        if (!any) return;",
                  "        if (VL_UNLIKELY(i == 10000)) VL_FATAL_MT(__FILE__, __LINE__, \"\", \"logic behind the inputs did not converge\");", "    }", "}"]
            return "\n".join(L)
        if r == "eval_ico":                              # (every call depends on input ports that changed)
            return f"void {nm}(Root* vlSelf, uint32_t ask) {{ ng_scan(vlSelf, NG_ASK + ask * NG_NI, {w0}, {n}); }}"
        it = iter(P["slots"][r])
        call = re.compile(re.escape(self.R) + r"___(\w+)\(vlSelf\);")
        return (f"void {nm}(Root* vlSelf) {{\n    auto& vlSelfRef = *vlSelf;\n    (void)vlSelfRef;\n" +
                call.sub(lambda m: f"ng_one(vlSelf, {next(it)});", P["L"][r][2]) + "}")

    def entry(self, P):
        """Entry points: a gated eval, called by the model's eval_step before Verilator's evaluation loop."""
        R = self.R
        m = re.search(r"\b(VlUnpacked<[^;]*,\s*(\d+)>|VlTriggerVec<\d+>)\s*__VnbaTriggered;", self.h)
        if not m and self.regfn["eval_nba"] in self.F:
            raise ValueError("no trigger vector")
        tv = "vlSelf->__VnbaTriggered"
        some = "false" if not m else " | ".join(f"{tv}[{i}]" for i in range(int(m.group(2)))) if m.group(2) else f"{tv}.any()"
        edge = "true"                                    # is a clock among the triggers?
        if self.loop and m:
            n = int(m.group(2)) if m.group(2) else (int(re.search(r"\d+", m.group(1)).group(0)) + 63) // 64
            edge = " | ".join(f"({tv}{f'[{i}]' if m.group(2) else f'.word({i})'} & {~self.loop.get(i, 0) & (1 << 64) - 1:#x}ULL)" for i in range(n))
        clear = "" if not m else " ".join(f"{tv}[{i}] = 0;" for i in range(int(m.group(2)))) if m.group(2) else f"{tv}.clear();"
        act = f"void {R}___{self.regfn['eval_act']}__ng({R}* vlSelf) {{ ng_act(vlSelf); }}\n" if self.regfn["eval_act"] in self.F else ""
        rates = ""
        if P["rates"]:                                   # changes of the input ports (those of the others: see wrapper)
            rates = "if (vlSelf->__VgRt && !vlSelf->__VgFresh) {\n" + "".join(
                f"    vlSelf->__VgCh[{i}] += ng_diff<{self.mem[x]['size'][0]}>(vlSelf->__VgShadow + {P['lay'][x]}, vlSelf, {P['lay'][x]}) != 0;\n"
                for i, x in enumerate(P["rates"]) if self.mem[x]["port"] == "IN") + "  }"
        on = self.icos is not None
        return act + ENTRY.replace("@CHECK0", "\n  const NgCheck check{vlSelf};" if on else "").replace("@CHECK1", "  check.done(ask);\n" if on else "").replace("@RATES", rates).replace("@R", R).replace("@ACT", f"{R}___{self.actfn}(vlSelf)").replace("@SOME", some).replace("@EDGE", edge).replace("@CLEAR", clear)

    def checks(self, P):
        "The code of CHECKS for this model."
        read = set().union(*(P["A"][fn][0] for fn in P["order"]))
        def row(x):
            return f'{{"{x}", offsetof(Root, {x}), {self.mem[x]["size"][0]}}},\n'
        vs = [x for x, v in self.mem.items() if v["size"] and (v["port"] or x in read and not re.match(r"__V(?!dfgRegularize|cellinp|cellout)", x))]
        ports = [self.asks["edge"], *self.asks["comb"], self.asks["edge"]] if self.phased(P["L"]) else [[]]
        at = [0]
        for ps in ports:
            at.append(at[-1] + len(ps))
        return CHECKS.replace("@VARS", "".join(map(row, vs))).replace("@PORTS", "".join(row(x) for ps in ports for x in ps)).replace(
            "@PORT0", ", ".join(map(str, at))).replace("@EVAL", (
            "for (bool f = true; @R___eval_ico(r, f); f = false) {}\n    do {\n      while (@R___eval_act(r)) {}\n    } while (@R___eval_nba(r));"
            if self.new else "@R___eval(r);")).replace("@ICOS", " ".join(f"{self.R}___{fn}(r);" for fn in self.icos)).replace("@R", self.R)

    def _dump(self, P):
        """A function that lists the number of sampled evals (recent samples count more, unless __VgStat was set from
        the start: then the samples are dense and count alike), whether Verilator's own code runs between them, the
        number of evals in which every call was timed, and then every gated function:
        name; in the samples: its runs, the evals it was triggered in, its time (TSC cycles); hot; static estimate of
        its time; in the timed evals: runs, time including the gate's work for it; output groups compared, of how many."""
        R = self.R
        return f"""void {R}___ng_dump({R}* r, FILE* f) {{
    static const char* const name[] = {{{", ".join(f'"{fn}"' for fn in P["order"])}}};
    static const uint32_t slot[] = {{{", ".join(str(P["fslots"][fn][0]) for fn in P["order"])}}};
    fprintf(f, "evals %.1f %d %u\\n", r->__VgSmp, r->__VgPlain, r->__VgAe);
    for (int i = 0; i < {len(P["order"])}; i++) {{
        const uint32_t s = slot[i];
        double c[3] = {{}};
        for (uint32_t k = 0; k < NG_NSLOT; k++)
            if (NG_FN[k].rep == s) for (int j = 0; j < 3; j++) c[j] += r->__VgSum[3 * k + j];
        uint64_t t = 0, n = 0;
        for (uint32_t k = 0; k < NG_NSLOT; k++) if (NG_FN[k].rep == s) t += r->__VgAt[k], n += r->__VgAn[k];
        fprintf(f, "%s %.2f %.2f %.0f %d %u %llu %llu %d %u\\n", name[i], c[0], c[1], c[2], int(r->__VgHot[s >> 6] >> (s & 63) & 1), NG_LEN[s],
                (unsigned long long)n, (unsigned long long)t, __builtin_popcountll(r->__VgNeed[s]), NG_FN[s].g1 - NG_FN[s].g0);
    }}
}}
"""

    def owners(self, fn, wl):
        """Weight of a function by the instance whose variables it writes: {path below the top module: weight}."""
        b, top = self.F[fn]["body"], self.V[1:] + "__DOT__"
        out, carry, last = collections.Counter(), 0, ""
        for x, y, W, cond, guarded in wl:
            w = weight(b[x:y])
            ps = sorted(z[z.find(top) + len(top):].split("__DOT__")[:-1] for z in W if top in z)
            if cond or not ps:                           # conditions and temporaries go with what follows them
                carry += w
                continue
            n = 0
            while n < min(len(ps[0]), len(ps[-1])) and ps[0][n] == ps[-1][n]:
                n += 1
            last = ".".join(ps[0][:n])
            out[last] += w + carry
            carry = 0
        if carry:
            out[last] += carry
        return dict(out)


COMMON = r'''typedef uint64_t ng_v4 __attribute__((vector_size(32), aligned(8), may_alias));
enum : uint8_t { NG_START, NG_SETTLE, NG_SAMPLE, NG_COUNT, NG_TRY, NG_STEADY, NG_FIXED };       // __VgPhase
inline bool ng_zero(const ng_v4& v) {
#ifdef __AVX__
  return __builtin_ia32_ptestz256((__v4di)v, (__v4di)v);
#else
  return (v[0] | v[1] | v[2] | v[3]) == 0;
#endif
}
template <class T> inline T ng_ld(const char* p) { T x; __builtin_memcpy(&x, p, sizeof x); return x; }
// N bytes of the tracked area at offset off: save them; do they differ from the copy?
template <size_t N> inline void ng_save(char* d, const Root* r, uint32_t off) {
  __builtin_memcpy(d, (const char*)r + NG_BASE + off, N);
}
template <size_t N> inline uint64_t ng_diff(const char* o, const Root* r, uint32_t off) {
  const char* const p = (const char*)r + NG_BASE + off;
  uint64_t d = 0;
  size_t i = 0;
  if constexpr (N >= 32) {
    ng_v4 v = {};
    for (; i + 32 <= N; i += 32) v |= *(const ng_v4*)(o + i) ^ *(const ng_v4*)(p + i);
    d = !ng_zero(v);
  }
  for (; i + 8 <= N; i += 8) d |= ng_ld<uint64_t>(o + i) ^ ng_ld<uint64_t>(p + i);
  if constexpr ((N & 4) != 0) { d |= ng_ld<uint32_t>(o + i) ^ ng_ld<uint32_t>(p + i); i += 4; }
  if constexpr ((N & 2) != 0) { d |= ng_ld<uint16_t>(o + i) ^ ng_ld<uint16_t>(p + i); i += 2; }
  if constexpr ((N & 1) != 0) d |= uint64_t(o[i] ^ p[i]);
  return d;
}
inline uint64_t ng_t0(const Root* r) { return VL_UNLIKELY(r->__VgPhase == NG_SAMPLE) ? __rdtsc() : 0; }
'''

RUNTIME = r'''
constexpr uint32_t NG_SETTLES = 4, NG_SAMPLES = 64, NG_TRIES = 4, NG_TRYEVALS = 64, NG_PERIOD = 8192, NG_LONGEST = 65536;   // evals
constexpr uint32_t NG_DENSE = 512;           // the period with __VgStat set (statistics of a whole run, see ng_dump)
constexpr uint32_t NG_REST = 63;             // samples at most between two comparisons with Verilator's own code
constexpr float NG_CLOCK = 25, NG_CALL = 12;  // TSC cycles: reading the clock; finding and calling a function
inline void ng_mark(Root* r, uint32_t a, uint32_t b) {
  for (uint32_t k = a; k < b; k++) r->__VgDirty[NG_DL[k].w] |= NG_DL[k].m;
}
// Marks the functions that read an input port that changed since the last eval
inline void ng_inputs(Root* r) {
  const ng_v4* const p = (const ng_v4*)((const char*)r + NG_BASE);
  ng_v4* const o = (ng_v4*)r->__VgShadow;
  for (uint32_t i = 0; i < NG_IN4; i++) {
    const ng_v4 x = o[i] ^ p[i];
    if (__builtin_expect(ng_zero(x), 1)) continue;
    o[i] = p[i];
    for (uint32_t j = 0; j < 4; j++)
      if (const uint64_t y = x[j])
        for (uint32_t k = NG_WI[4 * i + j], e = NG_WI[4 * i + j + 1]; k < e; k++)
          if (y & NG_MK[k].m) ng_mark(r, NG_MK[k].d0, NG_MK[k].d1);
  }
}
inline void ng_call(Root* r, uint32_t f) {
  if (VL_UNLIKELY(r->__VgTime)) {            // time it, or record that it ran (traces)
    if (r->__VgTime & 2) r->__VgTr[f >> 6] |= 1ull << (f & 63);
    if (r->__VgTime & 1) {
      const uint64_t t = __rdtsc();
      NG_FN[f].fn(r);
      const uint64_t d = __rdtsc() - t;
      if (d < 16ull * NG_LEN[f] + 20000) r->__VgAt[f] += d, r->__VgAn[f]++;   // (else something else ran on this core)
      return;
    }
  }
  NG_FN[f].fn(r);
}
inline void ng_count(Root* r, uint32_t f) { r->__VgCnt[3 * f + 1]++; }
inline void ng_one(Root* r, uint32_t f) {    // a call outside a scan
  if (VL_UNLIKELY(r->__VgPhase == NG_SAMPLE)) ng_count(r, f);
  if ((r->__VgDirty[f >> 6] | r->__VgHot[f >> 6]) >> (f & 63) & 1) ng_call(r, f);
}
// The functions of the words [w0, w0 + n), in order: those triggered (`on`) that are dirty or hot
inline void ng_scan(Root* r, const uint64_t* on, uint32_t w0, uint32_t n) {
  if (VL_UNLIKELY(r->__VgPhase == NG_SAMPLE))
    for (uint32_t k = 0; k < n; k++)
      for (uint64_t m = on[k]; m; m &= m - 1) ng_count(r, 64 * (w0 + k) + __builtin_ctzll(m));
  uint32_t runs = 0;
  for (uint32_t k = 0; k < n; k++) {
    uint64_t left = on[k];
    while (const uint64_t m = (r->__VgDirty[w0 + k] | r->__VgHot[w0 + k]) & left) {
      const uint32_t b = __builtin_ctzll(m);
      left &= ~1ULL << b;
      ng_call(r, 64 * (w0 + k) + b);
      runs++;
    }
  }
  r->__VgRuns += runs;
}
// Hot functions: those that would run in nearly every eval run in every eval. Nobody has to tell
// them that an input changed, so what only hot functions read is neither saved nor compared.
inline bool ng_cold(const Root* r, uint32_t a, uint32_t b) {  // is one of these functions not hot?
  for (uint32_t k = a; k < b; k++)
    if (NG_DL[k].m & ~r->__VgHot[NG_DL[k].w]) return true;
  return false;
}
void ng_needs(Root* r) {                     // the output groups that have to be compared, given the hot functions
  for (uint32_t f = 0; f < NG_NSLOT; f++) {
    uint64_t n = 0;
    for (uint32_t g = NG_FN[f].g0; g < NG_FN[f].g1; g++)
      if (ng_cold(r, NG_OUT[g].d0, NG_OUT[g].d1)) n |= 1ull << (g - NG_FN[f].g0);
    r->__VgNeed[f] = n;
  }
}
// Estimated time of the sampled evals with the current hot functions. c: per function its runs, the
// evals it was triggered in, and the time of one run.
float ng_cost(const Root* r, const float* c) {
  float t = 0;
  for (uint32_t f = 0; f < NG_NSLOT; f++, c += 3) {
    if (!(c[1] > 0)) continue;
    float x = c[2] + NG_CALL;
    for (uint32_t g = NG_FN[f].g0; g < NG_FN[f].g1; g++)
      if (r->__VgNeed[f] >> (g - NG_FN[f].g0) & 1) x += NG_OUT[g].cost;
    t += (r->__VgHot[f >> 6] >> (f & 63) & 1 ? c[1] : c[0]) * x;
  }
  return t;
}
// Choose the hot functions from the counts of the samples: those that ran in at least a share x of
// the evals they were triggered in, for the x with the least time (a hot function also spares its
// producers the compare). Functions that were never triggered are hot: that costs nothing.
void ng_decide(Root* r) {
  static thread_local float c[3 * NG_NSLOT];
  std::memset(c, 0, sizeof c);
  const float keep = r->__VgStat ? 1.f : 0.5f;
  r->__VgSmp = keep * r->__VgSmp + NG_SAMPLES;
  for (uint32_t f = 0; f < 3 * NG_NSLOT; f++) r->__VgSum[f] = keep * r->__VgSum[f] + r->__VgCnt[f];
  for (uint32_t f = 0; f < NG_NSLOT; f++)
    for (int i = 0; i < 3; i++) c[3 * NG_FN[f].rep + i] += r->__VgSum[3 * f + i];
  for (uint32_t f = 0; f < NG_NSLOT; f++)
    c[3 * f + 2] = c[3 * f] > 0 ? std::max(5.f, c[3 * f + 2] / c[3 * f] - NG_CLOCK) : NG_LEN[f];
  auto hot = [&](float x) {
    for (uint32_t w = 0; w < NG_NW; w++) r->__VgHot[w] = NG_ALWAYS[w];
    for (uint32_t f = 0; x <= 1 && f < NG_NSLOT; f++) {
      const uint32_t s = NG_FN[f].rep;
      if (NG_FN[f].fn && c[3 * s] >= x * c[3 * s + 1]) r->__VgHot[f >> 6] |= 1ull << (f & 63);
    }
    ng_needs(r);
  };
  float best = 0, bx = 2;
  for (const float x : {2.f, 0.97f, 0.88f, 0.7f, 0.45f, 0.2f, 0.f}) {
    hot(x);
    const float t = ng_cost(r, c);
    if (x == 2.f || t < best) best = t, bx = x;
  }
  hot(bx);
}
void ng_go(Root* r, bool gated) {            // how the next evals run
  if (gated && !r->__VgGo) r->__VgFresh = 1;
  if (!gated && r->__VgGo) r->__VgLast = 1;
  r->__VgGo = gated;
}
// After an eval: the end of a phase
void ng_next(Root* r) {
  if (r->__VgOn == 5) {                      // a test: every few evals with other hot functions, or without the gate
    uint64_t x = r->__VgHash;
    auto rnd = [&x] {
      uint64_t z = x += 0x9e3779b97f4a7c15ull;
      z = (z ^ z >> 30) * 0xbf58476d1ce4e5b9ull;
      z = (z ^ z >> 27) * 0x94d049bb133111ebull;
      return z ^ z >> 31;
    };
    const uint32_t k = rnd() & 3;
    for (uint32_t w = 0; w < NG_NW; w++) {
      const uint64_t hot = NG_ALWAYS[w] | (NG_VALID[w] & (k == 0 ? 0 : k == 1 ? ~0ull : k == 2 ? rnd() : rnd() & rnd()));
      r->__VgDirty[w] |= r->__VgHot[w] & ~hot;
      r->__VgHot[w] = hot;
    }
    ng_needs(r);
    r->__VgPhase = NG_STEADY;
    r->__VgWin = 1 + (rnd() & 7);
    ng_go(r, rnd() & 3);
    r->__VgHash = x;
    return;
  }
  switch (r->__VgPhase) {
    case NG_START:
    case NG_STEADY:                          // measure (again), with every function gated
      if (r->__VgOn == 2 || r->__VgOn == 3) {
        for (uint32_t w = 0; w < NG_NW; w++) r->__VgHot[w] = r->__VgOn == 2 ? NG_VALID[w] : NG_ALWAYS[w];
        r->__VgPhase = NG_FIXED;
        r->__VgWin = ~0u;
      } else {
        for (uint32_t w = 0; w < NG_NW; w++) {
          r->__VgDirty[w] |= r->__VgHot[w];
          r->__VgHot[w] = NG_ALWAYS[w];
        }
        r->__VgPhase = NG_SETTLE;
        r->__VgWin = NG_SETTLES;
      }
      ng_needs(r);
      ng_go(r, true);
      return;
    case NG_SETTLE:
      std::memset(r->__VgCnt, 0, sizeof r->__VgCnt);
      r->__VgPhase = NG_SAMPLE;
      r->__VgWin = NG_SAMPLES;
      return;
    case NG_SAMPLE:
      ng_decide(r);
      r->__VgTry = r->__VgOn == 1 && !r->__VgSkip ? 0 : NG_TRIES;
      if (r->__VgSkip) r->__VgSkip--;
      for (uint64_t& x : r->__VgTt) x -= x / 10;
      if (r->__VgStat) {                     // how long does every function take now, with the gate's work for it?
        r->__VgPhase = NG_COUNT;
        r->__VgWin = NG_SAMPLES;
        r->__VgTime = 1;
        r->__VgAe += NG_SAMPLES;
        return;
      }
      break;
    case NG_COUNT:
      r->__VgTime = 0;
      break;
    case NG_TRY:
      r->__VgTry++;
      if (r->__VgTry == 2 && r->__VgTt[1] > 2 * r->__VgTt[0]) r->__VgTry = NG_TRIES;    // (once each is enough)
      break;
    default:
      r->__VgWin = ~0u;
      return;
  }
  // Is Verilator's own code faster, which runs everything without any bookkeeping? By turns, both are timed.
  if (r->__VgTry < NG_TRIES) {
    r->__VgPhase = NG_TRY;
    r->__VgWin = NG_TRYEVALS + NG_SETTLES;
    ng_go(r, !(r->__VgTry & 1));
    return;
  }
  const bool plain = r->__VgPlain = r->__VgTt[1] < r->__VgTt[0];
  if (r->__VgPhase == NG_TRY) r->__VgSkip = r->__VgRest = 4 * r->__VgTt[1] < 5 * r->__VgTt[0] ? 0 : std::min(2 * r->__VgRest + 1u, NG_REST);
  uint64_t h = 1469598103934665603ULL + plain;   // the same choice as last time: look again later
  for (uint32_t w = 0; w < NG_NW && !plain; w++) h = (h ^ r->__VgHot[w]) * 1099511628211ULL;
  r->__VgPer = r->__VgStat ? NG_DENSE : h == r->__VgHash && r->__VgPer ? std::min(2 * r->__VgPer, NG_LONGEST) : NG_PERIOD;
  r->__VgHash = h;
  r->__VgPhase = NG_STEADY;
  r->__VgWin = r->__VgPer;
  ng_go(r, !plain);
}
'''

ENTRY = r'''void @R___ng_t1(@R* r, uint32_t f, uint64_t t0) {
  r->__VgCnt[3 * f + 2] += (uint32_t)std::min<uint64_t>(__rdtsc() - t0, 16ull * NG_LEN[f] + 20000);
  r->__VgCnt[3 * f]++;
}
// Called when the model evaluates: returns whether the gate has done all of it (else Verilator's evaluation loop does it)
bool @R___ng_enter(@R* vlSelf) {
  const bool tm = VL_UNLIKELY(vlSelf->__VgPhase == NG_TRY);
  const uint64_t t0 = tm ? __rdtsc() : 0;
  if (VL_UNLIKELY(!vlSelf->__VgGo)) {
    if (vlSelf->__VgLast) {                  // The previous values in which Verilator's code sees that an input changed are as old
      ng_inputs(vlSelf);                     // as its last run. An input that has the value of that time again would go unnoticed:
      ng_ico(vlSelf, 0);                     // the gate settles the inputs once more, and what it has put off.
      vlSelf->__VgLast = 0;
      vlSelf->__VgOpen = 0;
    }
    vlSelf->__VgT0 = t0;
    return false;
  }
  @RATES@CHECK0
  const uint64_t ti = VL_UNLIKELY(vlSelf->__VgTime) ? __rdtsc() : 0;
  if (VL_UNLIKELY(vlSelf->__VgFresh)) {      // after evals without the gate: everything may have changed
    for (uint32_t w = 0; w < NG_NW; w++) vlSelf->__VgDirty[w] = NG_VALID[w];
    std::memcpy(vlSelf->__VgShadow, (const char*)vlSelf + NG_BASE, 32 * NG_IN4);
    vlSelf->__VgFresh = 0;
  } else {
    ng_inputs(vlSelf);
  }
  const uint32_t ask = vlSelf->__VgAsk < NG_NASK ? vlSelf->__VgAsk : 0;
  ng_ico(vlSelf, ask);
  vlSelf->__VgOpen = ask ? 2 : 0;
  if (VL_UNLIKELY(ti)) vlSelf->__VgIn = __rdtsc() - ti;
  for (uint32_t i = 0;; i++) {
    while (@ACT) {}
    if (!(@SOME)) {
      if (VL_UNLIKELY(ask && i)) ng_ico(vlSelf, ask);
      break;
    }
    if (vlSelf->__VgOpen && (@EDGE)) {          // clocked logic must not see anything that is not settled
      ng_ico(vlSelf, 0);
      vlSelf->__VgOpen = 0;
      if (NG_LOOPS) continue;
    }
    ng_nba(vlSelf);
    vlSelf->__VgOpen |= NG_AFTER;
    @CLEAR
    if (VL_UNLIKELY(i == 10000)) VL_FATAL_MT(__FILE__, __LINE__, "", "evaluation did not converge");
  }
  if (tm && vlSelf->__VgWin <= NG_TRYEVALS) vlSelf->__VgTt[0] += (ask ? 2 : 1) * (__rdtsc() - t0);
@CHECK1  if (VL_UNLIKELY(--vlSelf->__VgWin == 0)) ng_next(vlSelf);
  return true;
}
// Has logic behind the inputs been put off that has to run for this (see __VgAsk)? Functions that are hot are not told of changes.
bool @R___ng_owes(const @R* r, uint32_t ask) {
  if (!r->__VgOpen || (!r->__VgGo && !r->__VgLast)) return false;
  if (ask >= NG_NASK) ask = 0;
  const uint64_t any = r->__VgOpen & 2 ? ~0ull : 0;
  uint64_t x = 0;
  for (uint32_t w = 0; w < NG_NI; w++) x |= (r->__VgDirty[w] | (r->__VgHot[w] & (any | NG_LAZY[w]))) & NG_ASK[ask * NG_NI + w];
  return x != 0;
}
// ... and after Verilator's loop has run
void @R___ng_leave(@R* vlSelf) {
  if (!vlSelf->__VgOn) {
    vlSelf->__VgPhase = NG_START;
    vlSelf->__VgGo = 0;
    vlSelf->__VgWin = 1;
    return;
  }
  if (vlSelf->__VgPhase == NG_TRY && vlSelf->__VgWin <= NG_TRYEVALS) vlSelf->__VgTt[1] += (vlSelf->__VgAsk ? 2 : 1) * (__rdtsc() - vlSelf->__VgT0);
  if (VL_UNLIKELY(--vlSelf->__VgWin == 0)) ng_next(vlSelf);
}
'''


CHECKS = r'''
// A check of the gate: after every eval, the design's variables against what Verilator's own code makes of the same moment
struct NgVar { const char* name; size_t off, size; };
const NgVar NG_VARS[] = {@VARS{nullptr, 0, 0}};
const NgVar NG_PORTS[] = {@PORTS{nullptr, 0, 0}};   // the ports that somebody reads after an eval, by __VgAsk
const uint32_t NG_PORT0[] = {@PORT0};
struct NgCheck {
  Root* const r;
  static char* buf(int i) {
    static thread_local std::vector<char> b[3];
    b[i].resize(sizeof(Root));
    return b[i].data();
  }
  explicit NgCheck(Root* r_) : r{r_} {
    std::memcpy(buf(0), (void*)r, sizeof(Root));
    r->__VgGo = r->__VgLast = r->__VgTime = 0;
    for (int i = 0; i < (NG_LOOPS ? 4 : 1); i++) { @ICOS }
    @EVAL
    std::memcpy(buf(1), (void*)r, sizeof(Root));
    std::memcpy((void*)r, buf(0), sizeof(Root));
  }
  int differ(const NgVar* a, const NgVar* b, const char* what) const {
    int n = 0;
    for (; a != b; a++) {
      const unsigned char *x = (const unsigned char*)r + a->off, *y = (const unsigned char*)buf(1) + a->off;
      if (!std::memcmp(x, y, a->size) || n++ >= 20) continue;
      size_t i = 0;
      while (x[i] == y[i]) i++;
      fprintf(stderr, "%s: %s: byte %zu of %zu is %02x, should be %02x\n", a->name, what, i, a->size, x[i], y[i]);
    }
    return n;
  }
  void done(uint32_t ask) const {
    static thread_local uint64_t evals = 0;
    evals++;
    int n = r->__VgOpen ? differ(NG_PORTS + NG_PORT0[ask], NG_PORTS + NG_PORT0[ask + 1], "read after this eval") : 0;
    std::memcpy(buf(2), (void*)r, sizeof(Root));
    r->__VgTime = 0;
    ng_ico(r, 0);
    n += differ(NG_VARS, NG_VARS + sizeof NG_VARS / sizeof *NG_VARS - 1, "when everything has settled");
    std::memcpy((void*)r, buf(2), sizeof(Root));
    if (!n) return;
    fprintf(stderr, "@R: the change gate is wrong in eval %llu (asked for %u): %d variables\n", (unsigned long long)evals, ask, n);
    fflush(stderr);
    std::_Exit(5);
  }
};
'''


def summary(P):
    ns = sum(map(len, P["slots"].values()))
    return (f"{len(P['order'])} functions in {ns} slots ({len(P['falways'])} always run); "
            f"{len(P['tracked'])} tracked members in {P['area']} bytes, output groups {' + '.join(str(sum(len(q[c][1]) for q in P['OG'].values())) for c in range(3))}; "
            f"{len(P['mems'])} memories, {len(P['opaque'])} opaque, {len(P['several'])} with several values behind the inputs, {len(P['LOOPS'])} in loops; "
            f"scan act {'yes' if 'eval_act' in P['GU'] else 'no'}, nba {'yes' if 'eval_nba' in P['GU'] else 'no'}")


def transform(md, dry=False, count=False, rates=None, asks=None, check=CHECK):
    """Rewrite a Verilator --Mdir in place (between verilator and make). rates: how often the members change (a function
    from member names to {name: changes per cycle in each workload}), to cut the logic into functions by activity
    (tools/regroup.py). count: the model can count how often every member changes (for traces). asks: {"comb": [the
    output ports that are published after an eval of a phase], "edge": the ports published after the other evals}: with
    __VgAsk = 1 + the index of a phase, an eval settles only what it has to (len(comb) + 1: what the others need).
    Returns a one-line summary; leaves the directory unchanged if the code is not recognised."""
    note = ""
    try:
        m = Model(md)
        m.check()
        m.asks = asks
        m.icos = m.lists()["eval_ico"][0] if check else None
        rt = rates(m.mem) if rates else {}
        if rt:
            import regroup
            g = regroup.Regroup(m, sys.modules[__name__], rt, rates.changed(m.mem) if getattr(rates, "changed", None) else None)
            if g.run():
                note = f"; regrouped {g.stat['statements']} statements of {g.stat['functions']} functions into {g.stat['groups']}, " \
                       f"{g.stat['twins']} repeat logic behind the inputs, {g.stat['promoted']} locals shared, {g.stat['lazy']} statements put off, {g.stat['again']} more hear of clock edges; {len(rt)} rates"
        P = m.plan(count)
        hb, src = m.header(P), m.sources(P)
        R, V = m.R, m.V
        edits = collections.defaultdict(list)            # file -> [(start, end, before, after)]
        for fn in P["order"]:                            # a write to a memory marks its readers
            F = m.F[fn]
            if F.get("inline"):
                continue
            for x, y, W, cond, guarded in P["A"][fn][3]:
                ks = sorted(W & set(P["MW"][fn]))
                if not ks:
                    continue
                if cond:
                    raise ValueError(f"memory written in a condition in {fn}")
                edits[F["file"]].append((F["bstart"] + x, F["bstart"] + y, *m.around(P, fn, F["body"][x:y], ks)))
        mk = os.path.join(md, f"{V}_classes.mk")
        mkt = open(mk).read()
        if "VM_CLASSES_FAST += \\\n" not in mkt:
            raise ValueError("unrecognised class list")
        pro = "auto& vlSelfRef = std::ref(*vlSelf).get();\n"
        fn = m.regfn["eval_act"]
        if P["L"]["eval_act"][0]:                        # logic in the act region: Verilator's scheduling function enters the gate
            F = m.F[fn]
            i = F["body"].find(pro)
            if i < 0:
                raise ValueError(f"{fn}: unrecognised prologue")
            at = F["bstart"] + i + len(pro)
            edits[F["file"]].append((at, at, f"    if (vlSelfRef.__VgGo) {{\n        {R}___{fn}__ng(vlSelf);\n        return;\n    }}\n", ""))
        new = {}
        for path, es in edits.items():
            txt = m.read(path)
            for x, y, pre, post in sorted(es, reverse=True, key=lambda e: (e[0], e[1])):
                txt = txt[:x] + pre + txt[x:y] + post + txt[y:]
            new[path] = txt
        if P["L"]["eval_act"][0]:
            path, head = m.F[fn]["file"], f"{m.F[fn]['ret']} {R}___{fn}({R}* vlSelf) {{\n"
            if new[path].count(head) != 1:
                raise ValueError("function head not found: " + head.strip())
            new[path] = new[path].replace(head, f"void {R}___{fn}__ng({R}* vlSelf);\n" + head, 1)
        # the model evaluates: the gate first
        path = os.path.join(md, f"{V}.cpp")
        txt = new.get(path, m.read(path))
        q = re.search(r"^void " + re.escape(V) + r"::eval_step\(\) \{\n(    VL_DEBUG_IF\([^\n]*\n)?(.*?)^\}\n", txt, re.S | re.M)
        if not q:
            raise ValueError("eval_step not found")
        txt = (txt[:q.start()] + f"bool {R}___ng_enter({R}* vlSelf);\nvoid {R}___ng_leave({R}* vlSelf);\n" + txt[q.start():q.start(2)] +
               f"    {R}* const ngr = &(vlSymsp->{'vlInst.TOP' if 'vlSymsp->vlInst.TOP' in txt else 'TOP'});\n"
               f"    if (VL_LIKELY({R}___ng_enter(ngr))) return;\n" + q.group(2) + f"    {R}___ng_leave(ngr);\n" + txt[q.end(2):])
        new[path] = txt
        if m.new:                                        # every file that names a port
            for path in glob.glob(os.path.join(md, "*.cpp")) + glob.glob(os.path.join(md, "*.h")):
                if path not in new and path != m.hdr and "__VprimaryPorts" in open(path).read():
                    new[path] = m.read(path)
    except (ValueError, IndexError, KeyError) as e:
        return f"nbagate: skipped ({type(e).__name__}: {e})"
    if dry:
        return "nbagate: " + summary(P) + note + " (dry run)"
    for path, txt in new.items():
        open(path, "w").write(txt)
    open(m.hdr, "w").write(hb)
    for f, txt in src.items():
        open(os.path.join(md, f), "w").write(txt)
    # for tools/autosplit.py: the instances each function works for; the words of the dirty bitmap of the ico region;
    # estimated time of the function in each slot; the members whose changes are counted
    est = {n: P["est"][fn] for fn in P["order"] for n in P["fslots"][fn]}
    json.dump({"ico": P["rng"]["eval_ico"], "lazy": bool(m.lazy), "len": [est.get(n, 0) for n in range(P["nslot"])], "own": {fn: m.owners(fn, P["A"][fn][3]) for fn in P["order"]}, "rates": P["rates"]},
              open(os.path.join(md, f"{V}__gate.json"), "w"))
    own = "".join(f"\t{f[:-4]} \\\n" for f in src if f.endswith(".cpp"))
    open(mk, "w").write(mkt.replace("VM_CLASSES_FAST += \\\n", "VM_CLASSES_FAST += \\\n" + own, 1))
    for g in glob.glob(os.path.join(md, "*.gch")):       # precompiled headers hold the old class
        os.remove(g)                                     # (make only rebuilds them from __pch.h)
    return "nbagate: " + summary(P) + note


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(transform(sys.argv[1], dry="--dry" in sys.argv))
