#!/usr/bin/env python3
"""Change-gated input-combinational (ico) region for Verilator 5 partitions.

Verilator 5.032 reruns every ico function on every eval(): `__VicoFirstIteration` is set on
each call and is bit 0 of every ico trigger mask. For a monolithic model the ico region is
small (clock, reset, pads). For a partition, whose top-level inputs are thousands of
boundary bits, it covers all logic that is combinational from those inputs, and on
OpenTitan Earl Grey it was 55% of a partition's evaluation time while the data inputs
changed in only about a fifth of its evals.

This module post-processes the C++ that Verilator emits (between verilator and make):

  * the inputs are split into "small" ones, whose forward cone through the ico functions
    is small (clocks, most handshake and status signals), and "big" ones (buses, resets);
  * for every ico function a slice is emitted that holds only the statements in the
    forward cone of the small inputs, plus the statements computing the locals that cone
    reads (backward closure over function locals);
  * at the start of eval() the big inputs are compared with a copy taken at the previous
    eval. If none changed, the first ico iteration runs the slices instead of the full
    functions; otherwise (and in every later ico iteration, and on the first eval) it runs
    the full functions as before.

Why this is exact: Verilator replicates every piece of logic into each region whose
triggers can change its inputs (V3SchedReplicate), so a statement in the ico region that
also reads internal state is re-run in the act/nba region when that state changes. The ico
copy is only responsible for top-level input changes. With the big inputs unchanged, a
statement outside the forward cone of the small inputs reads only unchanged inputs and
values that are already current, so its result is what it already holds. Statements in
the cone run in their original order. Values a cone statement writes that an earlier
statement reads are caught by the ico change triggers (bits >= 1), whose second iteration
runs the full functions. The snapshot of big inputs is a member of the root object, so
a checkpoint (memcpy of the root) restores it together with the model state.

The analysis is deliberately conservative: an identifier counts as written when it
appears anywhere in the left-hand side of an assignment or as an argument of a macro
that writes through an argument (VL_ASSIGN*, VL_ZERO*, and the macros with a wide result,
which take the result as an argument). Any statement calling another function joins the
cone. Unrecognised function structure leaves the model unchanged.

  tools/icogate.py OBJ_DIR [--dry]     transform a Verilator --Mdir, or report only
"""
import glob
import os
import re
import sys

ID = re.compile(r"\b([A-Za-z_]\w*)\b")
IN_DECL = re.compile(r"VL_IN(8|16|64|W)?\((\w+),(\d+),(\d+)(?:,(\d+))?\)")
IN_TYPE = {"8": "CData", "16": "SData", None: "IData", "": "IData", "64": "QData"}
TH = float(os.environ.get("HDLPDES_ICOGATE_TH", "0.01"))   # cone size limit for a "small" input
MARK = "// hdlpdes icogate"


def split_stmts(body):
    """The top-level statements of a function body (an if/else chain is one statement)."""
    out, i, n, start, depth, par = [], 0, len(body), 0, 0, 0
    while i < n:
        c = body[i]
        if c == '"':
            i += 1
            while body[i] != '"':
                i += 2 if body[i] == '\\' else 1
        elif c == '/' and body[i + 1] == '/':
            i = body.index('\n', i)
            continue
        elif c == '/' and body[i + 1] == '*':
            i = body.index('*/', i) + 2
            continue
        elif c == '(':
            par += 1
        elif c == ')':
            par -= 1
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0 and par == 0 and not re.match(r"\s*else\b", body[i + 1:i + 40]):
                out.append(body[start:i + 1])
                start = i + 1
        elif c == ';' and depth == 0 and par == 0:
            out.append(body[start:i + 1])
            start = i + 1
        i += 1
    if body[start:].strip():
        raise ValueError("unparsed tail: " + body[start:start + 200])
    return [s.strip() for s in out if s.strip()]


def _lvalue_ids(s, k):
    """identifiers in the lvalue that ends just before position k (an assignment operator)."""
    j, d = k, 0
    while j > 0:
        c = s[j - 1]
        if c in ")]":
            d += 1
        elif c in "([":
            if d == 0:
                break
            d -= 1
        elif d == 0 and c in ";{}?:,!=<>|&^+-*/%~":
            break
        j -= 1
    return ID.findall(s[j:k])


def _writes_through_args(m):
    if m.startswith(("VL_ASSIGN", "VL_ZERO", "VL_SET", "VL_CONST_W", "VL_MEMSET", "VL_ALLONES")):
        return True
    suffix = m.rsplit("_", 1)[-1]
    return suffix[:1] == "W"


def writes(s):
    w = set()
    for m in re.finditer(r"(?:<<|>>|[-+*/%|&^])?=(?!=)", s):
        k = m.start()
        if s[k - 1:k] in "!<>=" and m.group(0) == "=":
            continue                                   # !=, <=, >=, ==
        w.update(_lvalue_ids(s, k))
    for m in re.finditer(r"\b(VL_\w+)\(", s):
        if _writes_through_args(m.group(1)):
            j, d = m.end(), 1
            while d:
                d += {'(': 1, ')': -1}.get(s[j], 0)
                j += 1
            w.update(ID.findall(s[m.end():j]))
    if re.search(r"\+\+|--", s):
        w.update(ID.findall(s))                        # not seen in Verilator output; be safe
    return w


class Model:
    def __init__(self, md):
        self.md = md
        hdrs = glob.glob(os.path.join(md, "*___024root.h"))
        if len(hdrs) != 1:
            raise ValueError("no root header")
        self.hdr = hdrs[0]
        self.root = os.path.basename(self.hdr)[:-2]
        h = open(self.hdr).read()
        self.members = set(re.findall(r"\b(\w+)\s*;", h)) | set(re.findall(r"VL_\w+\((\w+)", h))
        self.inputs = [(m.group(2), m.group(1), m.group(5)) for m in IN_DECL.finditer(h)]
        self.funcs = {}                                  # name -> (file, start, end, body)
        fre = re.compile(r"^(?:VL_INLINE_OPT )?(?:void|bool) " + self.root + r"___(\w+)\(" + self.root +
                         r"\* vlSelf\) \{\n(.*?)^\}\n", re.S | re.M)
        for f in glob.glob(os.path.join(md, self.root + "__DepSet_*.cpp")):
            if f.endswith("__Slow.cpp"):
                continue
            txt = open(f).read()
            for m in fre.finditer(txt):
                self.funcs[m.group(1)] = (f, m.start(), m.end(), m.group(2))
        if "eval_ico" not in self.funcs or "eval" not in self.funcs:
            raise ValueError("no _eval_ico/_eval")
        ev = self.funcs["eval_ico"][3]
        body = ev.partition("    // Body\n")[2]
        self.blocks = re.findall(r"    if \((.*?)\) \{\n((?:        " + self.root + r"___\w+\(vlSelf\);\n)+)    \}\n",
                                 body)
        if re.sub(r"    if \((.*?)\) \{\n((?:        " + self.root + r"___\w+\(vlSelf\);\n)+)    \}\n", "",
                  body).strip():
            raise ValueError("unrecognised _eval_ico")
        self.calls = []
        for cond, b in self.blocks:
            for fn in re.findall(self.root + r"___(\w+)\(vlSelf\)", b):
                if fn not in self.funcs:
                    raise ValueError("ico function not found: " + fn)
                self.calls.append(fn)
        self.parsed = {}
        for fn in dict.fromkeys(self.calls):
            body = self.funcs[fn][3]
            init, sep, rest = body.partition("    // Body\n")
            if not sep:
                raise ValueError("no body marker in " + fn)
            loc = set(re.findall(r"^\s+\w+(?:<\d+>)?(?:/\*[^*]*\*/)?\s+(\w+);", init, re.M))
            stmts = split_stmts(rest)
            info = []
            for s in stmts:
                known = self.members | loc
                r = frozenset(x for x in ID.findall(s) if x in known)
                w = frozenset(x for x in writes(s) if x in known)
                call = bool(re.search(r"\w+\((?:vlSelf|vlSymsp)\b(?!Ref)", s))
                info.append((len(s), r, w, call or "VL_DEBUG_IF" in s))
            self.parsed[fn] = (init, stmts, loc, info)

    def cone(self, hot):
        """Statements to run when only `hot` inputs changed, per function in call order.
        Forward: a statement joins when it reads a changed value, or writes one (a later
        writer of a variable the cone wrote must run again, or the earlier cone write would
        be the final one). Backward: a statement joins when it writes a value that a joined
        statement reads and that is not already current at that point: every function local,
        and every member written by more than one statement of the pass (a default followed
        by a conditional update, `x = 0; if (a) x |= b;`, holds the final value of the
        previous pass, not the default)."""
        nw = {}
        for fn in self.calls:
            for n, r, w, call in self.parsed[fn][3]:
                for x in w:
                    nw[x] = nw.get(x, 0) + 1
        multi = {x for x, k in nw.items() if k > 1 and x in self.members}
        out = {fn: [False] * len(self.parsed[fn][3]) for fn in self.calls}
        hot0 = set(hot)
        while True:
            changed = False
            # forward: re-running a statement changes (or re-produces) what it writes; the
            # readers and later writers of those values must run too
            hot = set(hot0)
            for fn in self.calls:
                init, stmts, loc, info = self.parsed[fn]
                c = out[fn]
                for k, (n, r, w, call) in enumerate(info):
                    if not c[k] and (call or (r & hot) or (w & hot)):
                        c[k] = changed = True
                    if c[k]:
                        hot |= w                         # (locals stay: over-approximation)
            # backward: values a selected statement reads must be as of that point
            need = set()
            for fn in reversed(self.calls):
                init, stmts, loc, info = self.parsed[fn]
                c, lneed = out[fn], set()
                for k in range(len(info) - 1, -1, -1):
                    n, r, w, call = info[k]
                    if not c[k] and ((w & lneed) or (w & need)):
                        c[k] = changed = True
                    if c[k]:
                        lneed |= (r & loc)
                        need |= (r & multi) - loc
            if not changed:
                return out

    def size(self, cones):
        return sum(n for fn, c in cones.items() for (n, *_), x in zip(self.parsed[fn][3], c) if x)

    def total(self):
        return sum(n for fn in self.calls for n, *_ in self.parsed[fn][3])

    def plan(self):
        tot = self.total()
        per = {nm: self.size(self.cone([nm])) for nm, *_ in self.inputs}
        small = [nm for nm, *_ in self.inputs if per[nm] <= TH * tot]
        big = [nm for nm, *_ in self.inputs if nm not in small]
        cones = self.cone(small)
        return small, big, cones, tot, self.size(cones)

    # ---------------------------------------------------------------------------------
    def apply(self, small, big, cones):
        R = self.root
        edits = {}                                       # file -> list of (pos, text) inserts
        # 1. slices, after each function
        sliced = set()
        for fn in dict.fromkeys(self.calls):
            c = cones[fn]
            if not any(c):
                continue
            init, stmts, loc, info = self.parsed[fn]
            f, st, en, body = self.funcs[fn]
            keep = "\n".join("    " + s for s, x in zip(stmts, c) if x)
            txt = (f"\n{MARK}: forward cone of the small inputs\nvoid {R}___{fn}__icos({R}* vlSelf) {{\n"
                   f"{init}    // Body\n{keep}\n}}\n")
            edits.setdefault(f, []).append((en, txt))
            sliced.add(fn)
        # 2. _eval_ico
        f, st, en, body = self.funcs["eval_ico"]
        protos = "".join(f"void {R}___{fn}__icos({R}* vlSelf);\n" for fn in sorted(sliced)) + \
            f"bool {R}___ico_gate({R}* vlSelf);\n"
        nb = body
        for cond, calls in self.blocks:
            fns = re.findall(R + r"___(\w+)\(vlSelf\)", calls)
            other = re.sub(r"\((0x[0-9a-fA-F]+|\d+)ULL & vlSelfRef\.__VicoTriggered\.word\(0U\)\)",
                           lambda m: f"({int(m.group(1), 0) & ~1:#x}ULL & vlSelfRef.__VicoTriggered.word(0U))", cond)
            scalls = "".join(f"            {R}___{fn}__icos(vlSelf);\n" for fn in fns if fn in sliced)
            old = f"    if ({cond}) {{\n{calls}    }}\n"
            inner = calls.replace("        ", "            ")
            new = (f"    if ({cond}) {{\n        if (!vlSelfRef.__VicoSmall || ({other})) {{\n{inner}        }}"
                   + (f" else {{\n{scalls}        }}\n" if scalls else "\n") + "    }\n")
            assert nb.count(old) == 1, old
            nb = nb.replace(old, new)
        # 3. _eval: decide once per eval
        fe, se, ee, ebody = self.funcs["eval"]
        tok = "    vlSelfRef.__VicoFirstIteration = 1U;\n"
        if ebody.count(tok) != 1:
            raise ValueError("unrecognised _eval")
        nebody = ebody.replace(tok, tok + f"    vlSelfRef.__VicoSmall = {R}___ico_gate(vlSelf);\n")
        # 4. gate function, next to _eval_ico
        g = [f"\n{MARK}: true when no big input changed since the previous eval",
             f"bool {R}___ico_gate({R}* vlSelf) {{", "    auto& vlSelfRef = std::ref(*vlSelf).get();",
             "    bool same = vlSelfRef.__VicoGateInit;"]
        for nm in big:
            g.append(f"    if (std::memcmp(&vlSelfRef.{nm}, &vlSelfRef.__Vicoprev_{nm}, sizeof(vlSelfRef.{nm}))) "
                     f"{{ same = false; std::memcpy(&vlSelfRef.__Vicoprev_{nm}, &vlSelfRef.{nm}, sizeof(vlSelfRef.{nm})); }}")
        g += ["    vlSelfRef.__VicoGateInit = 1;", "    return same;", "}\n"]
        # 5. header members (default-initialised; part of the root object, so checkpoints carry them)
        h = open(self.hdr).read()
        decl = ["    // hdlpdes icogate", "    CData __VicoGateInit = 0;", "    CData __VicoSmall = 0;"]
        types = {nm: (f"VlWide<{wd}>" if k == "W" else IN_TYPE[k]) for nm, k, wd in self.inputs}
        decl += [f"    {types[nm]} __Vicoprev_{nm}{{}};" for nm in big]
        anchor = "\n  public:\n"
        i = h.index(anchor) + len(anchor)
        h = h[:i] + "\n".join(decl) + "\n" + h[i:]
        if "#include <cstring>" not in h:
            h = h.replace('#include "verilated.h"', '#include "verilated.h"\n#include <cstring>', 1)
        # write: eval_ico file gets protos + gate + new body; other edits by position
        edits.setdefault(f, []).append((st, None))      # marker to replace body below
        for path in edits:
            txt = open(path).read()
            ins = sorted(edits[path], key=lambda x: -x[0])
            for pos, t in ins:
                if t is not None:
                    txt = txt[:pos] + t + txt[pos:]
            if path == f:
                assert txt.count(body) == 1
                hdr_line = f"void {R}___eval_ico({R}* vlSelf) {{\n"
                txt = txt.replace(body, nb, 1)
                txt = txt.replace(hdr_line, protos + "\n".join(g) + "\n" + hdr_line, 1)
            if path == fe:
                assert txt.count(ebody) == 1
                txt = txt.replace(ebody, nebody, 1)
            open(path, "w").write(txt)
        if fe not in edits:
            txt = open(fe).read()
            assert txt.count(ebody) == 1
            open(fe, "w").write(txt.replace(ebody, nebody, 1))
        txt = open(fe).read()
        ehead = f"void {R}___eval({R}* vlSelf) {{\n"
        assert txt.count(ehead) == 1
        if fe != f:
            txt = txt.replace(ehead, f"bool {R}___ico_gate({R}* vlSelf);\n\n" + ehead, 1)
        open(fe, "w").write(txt)
        open(self.hdr, "w").write(h)


def transform(md, dry=False):
    """Returns a one-line summary. Leaves the directory unchanged when the code is not
    recognised or nothing would be gained."""
    try:
        m = Model(md)
    except (ValueError, IndexError) as e:
        return f"icogate: skipped ({e})"
    if any(MARK in open(m.funcs[fn][0]).read() for fn in ("eval_ico",)):
        return "icogate: already applied"
    small, big, cones, tot, cs = m.plan()
    s = (f"icogate: {len(m.calls)} ico functions, {tot} bytes; {len(small)} small inputs, "
         f"{len(big)} big; slice {cs} bytes ({cs / max(tot, 1):.1%})")
    if dry or tot == 0 or not small:
        return s + (" (dry run)" if dry else " (unchanged)")
    m.apply(small, big, cones)
    return s + "; big: " + " ".join(big)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    print(transform(sys.argv[1], dry="--dry" in sys.argv))
