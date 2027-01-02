#!/usr/bin/env python3
"""Cut the logic of a Verilator 5 model into functions by activity and design instance, for change gating
(tools/nbagate.py).

Verilator emits the logic of a clock domain as a few long functions, in an order that follows the data flow and mixes
all instances of the partition; it also merges `if (reset)` statements of thousands of flip-flops into one. A gate that
runs whole functions then evaluates 10,000 statements because one input of one of them changed. This pass cuts the
functions of the nba region (what follows a clock edge) and of the ico region (what follows the input ports) into
statements and puts them together again:

  * Consecutive calls under the same trigger guard form one sequence of statements. An if/else that writes more than
    one variable is cut into one statement per statement of its branches (the condition is kept in a temporary if the
    branches change what it reads).
  * Two statements keep their order if one writes what the other reads or writes (whole members and locals; array
    elements count as the array). Statements that write the same variable stay together: apart, the variable would take
    a value in between, and its readers would see it change in every cycle.
  * Statements that have to run in the same cycles go together. A trace says in which cycles each variable changed, and a
    function runs whenever one of its statements has to, so its price is known: clusters are joined as long as running
    some statements in vain costs less than one more function and the values that go from one to the other. Statements
    that read nothing that changed in the trace belong to the instance of the variables they write, and the instance tree
    is cut into clusters of bounded size.
  * Combinational logic that depends on both input ports and registers is there twice, once in each region. If the caller
    says which output ports are needed when (Model.asks), the copy in the nba region is only kept for what is needed right
    after the clock edge. The rest is left to the copy in the ico region, which then runs once, when its inputs have arrived
    and somebody waits for the result, or before the next clock edge (Model.lazy: the changes it has to hear of).
    Otherwise the ico region has settled what the ports changed when a clock edge comes: the statements that are the same,
    word for word, in both regions get functions of their own in the nba region (Model.twins), and changes in the ico region
    do not wake them.
  * Statements of the ico region are kept apart by the phases in which they are needed.
  * A list scheduler emits the statements in an order that the dependencies allow, in as few runs per cluster as it
    can, and in a run those under the same condition one after the other. Every run becomes a function. Locals used by
    more than one become members.

The original functions stay for ungated evaluation (`__VgOn` = 0).
"""
import collections
import heapq
import os
import re

MAXW, MINW = 700, 80            # largest cluster of quiet statements and smallest function of them (variables and operators)
BUSY = 0.1                       # share of the cycles from which on a function is busy, and a variable of which only the number of changes is known
OP, CALL, KEEP, GIVE = 0.6, 60, 8, 4     # TSC cycles: an operator, running a function, having one, a word that goes from one to another
CENTERS = 1200                   # clusters of statements to start with (see together)
BETWEEN, REACH = 300, 3000       # most weight between two writes of a variable for one node, and nodes to look at (see nodes)
PRO = "auto& vlSelfRef = std::ref(*vlSelf).get();\n"
LOCAL = re.compile(r"((?:::)?(?:VlWide<\d+>|VlUnpacked<.*>|[CSIQE]Data|double|float)\s*(?:/\*[^*]*\*/)?)\s*(\w+)\s*;", re.S)
IDENT = re.compile(r"(?<![\w.])[A-Za-z_]\w*")
TEMP = re.compile(r"vlSelfRef\.(__Vgl(?:c\d+|\d+__\w+))\b")
PURE_CALL = re.compile(r"\b(?!VL_)(\w+)\(")
# a write of some bits of a word: x = ((mask & x) | value)
SOME = re.compile(r"(vlSelfRef\.(\w+)(?:\[((?:0x)?[0-9a-fA-F]+)U?\])?)=\(\((0x[0-9a-fA-F]+|\d+)U(?:LL)?&(?:\((?:::)?IData\)\(\1\)|\1)\)\|(.*)\);", re.S)
BITS = {"CData": 8, "SData": 16, "IData": 32, "EData": 32, "QData": 64}
HOT = "busy"


class Item:
    __slots__ = ("conds", "text", "R", "W", "w",         # conditions ((text, reads, value)), reads, writes, size
                 "K", "M", "old",                        # what it writes in every case, in some case, what it reads: see writes()
                 "need", "id")                           # phases that need it (bits); see key()


class Node:
    __slots__ = ("its", "at", "R", "W", "w", "cl", "succ", "npred", "rate", "sig", "path", "twin", "need", "lazy")   # statements that stay together


class Regroup:
    def __init__(self, m, N, rates, sigs=None, busy=float(os.environ.get("HDLPDES_BUSY", BUSY)), maxw=int(os.environ.get("HDLPDES_MAXW", MAXW)), minw=int(os.environ.get("HDLPDES_MINW", MINW))):
        """rates: {member: (changes per cycle, in each workload)}. sigs: (number of recorded cycles, {member: those in which it
        changed, one bit each}); a busy variable without them counts as one that always changes"""
        self.m, self.N, self.rates, self.busy, self.maxw, self.minw = m, N, rates, busy, maxw, minw
        self.zero = (0.0,) * len(next(iter(rates.values())))
        self.est = dict(rates)                   # ... and estimates for the other members
        self.ncyc, self.sigs = sigs or (1, {x: 1 for x, r in rates.items() if max(r) >= busy})
        self.esig = dict(self.sigs)
        self.call = float(os.environ.get("HDLPDES_CALL", CALL))      # (tools/fuzz.py makes functions cheap, to get many of them)
        self.keep, self.give = KEEP * self.call / CALL, GIVE * self.call / CALL
        self.between = int(os.environ.get("HDLPDES_BETWEEN", BETWEEN))
        self.ntemp, self.cdef = 0, {}            # conditions kept in a temporary
        self.settled = set()                     # the statements of the ico region
        self.decl = {}                           # promoted-local candidates: name -> C++ type
        self.shapes = {}
        self.top = m.V[1:] + "__DOT__"           # (hierarchical names start with the top module's)
        self.stat = collections.Counter()

    # ---------------------------------------------------------------- statements
    def items(self, fn, k):
        """The statements of a function as items; its locals are renamed to (pseudo) members __Vgl<k>__<name>."""
        N, b = self.N, self.m.F[fn]["body"]
        i = b.find(PRO)
        if i < 0:
            raise ValueError(f"{fn}: unrecognised prologue")
        b = b[i + len(PRO):]
        b = re.sub(r"^#ifdef VL_DEBUG\n.*?^#endif.*?\n", "", b, flags=re.S | re.M)
        src = N.Src(b)
        loc, rest = {}, []
        for x, y in src.statements(0, len(b)):   # (declarations come first, in 5.032 each with an initialization after it)
            q = LOCAL.fullmatch(b[x:y])
            if q:
                loc[q.group(2)] = q.group(1)
            else:
                rest.append(b[x:y])
        if loc:
            for q, t in loc.items():
                self.decl[f"__Vgl{k}__{q}"] = t
            b = IDENT.sub(lambda q: f"vlSelfRef.__Vgl{k}__{q.group(0)}" if q.group(0) in loc else q.group(0), "\n".join(rest))
            src = N.Src(b)
        out = []
        for x, y in src.statements(0, len(b)):
            self.cut(src, x, y, (), out)
        return self.live(out, {f"__Vgl{k}__{q}" for q in loc}) if loc else out

    def live(self, its, mine):
        """The items without those that only give the locals `mine` values that nothing reads: 5.032 sets every local to 0 first,
        and most are overwritten before they are used."""
        def words(x, i):
            n, _ = self.shape(x)
            return {(x, j) for j in range(n)} if n and i is None else {(x, i)}
        dead, out = set().union(*(words(x, None) for x in mine)), []
        for it in reversed(its):                 # dead: what will be overwritten before it is read (or never read) from here on
            if it.W and it.W <= mine and all(words(x, i) <= dead for x, i, _ in it.M):
                continue
            if not it.conds:
                dead.update(*(words(x, i) for x, i, m in it.K if m is None and x in mine))
            dead.difference_update(*(words(x, i) for x, i in it.old))
            out.append(it)
        return out[::-1]

    def effects(self, src, x, y):
        """(members read, members written) by the statement s[x:y]"""
        lv, R, W = [], set(), set()
        src.leaves(x, y, False, lv)
        for a, b, guarded, cond in lv:
            r, k, w = self.m.effects(src.s[a:b])
            R.update(q for q, _ in r)
            W |= w
        return R, W

    def writes(self, src, x, y):
        """Of the statement s[x:y]: what it writes in every case and what it writes in some case, each as {(member, constant index
        or None: all of it, mask or None: all bits)}, and what it reads: {(member, constant index or None)}. A write of some
        bits of a word leaves the others alone; it does not count as reading them."""
        N, s = self.N, src.s

        def words(ks):
            return {(a, i and int(i.strip("[]U"), 0)) for a, i in ks}
        q = N.IFP.match(s, x, y)
        if not q:
            if s[x] == "{":
                rs = [self.writes(src, a, b) for a, b in src.statements(x + 1, src.match(x))]
                return tuple(set().union(*(r[i] for r in rs)) for i in range(3))
            t = s[x:y]
            p = SOME.fullmatch(re.sub(r"/\*.*?\*/|\s+", "", t, flags=re.S))
            if p and p.group(2) not in N.MEMB.findall(p.group(5)) and self.balanced(p.group(5)) and not N.writes_args(p.group(5)):
                k = {(p.group(2), p.group(3) and int(p.group(3), 0), ~int(p.group(4), 0))}
                return k, k, words(self.m.effects("(" + p.group(5) + ")")[0])
            R, K, W = self.m.effects(t)
            k = {(a, i, None) for a, i in words(K)}
            m = {(a, None, None) for a in W if N.writes_args(t) or a not in {b for b, _, _ in k}}
            return k, k | m, words(R)
        e = src.match(q.end() - 1)
        c = words(self.m.effects(s[q.end() - 1:e + 1])[0])
        j = N.LEAD.match(s, e + 1, y).end()
        if s[j] == "{":
            k = src.match(j) + 1
        else:
            j, k = src.statements(j, y)[0]
        q = N.ELSEP.match(s, k, y)
        a, b = self.writes(src, j, k), self.writes(src, q.end(), y) if q else (set(), set(), set())
        return a[0] & b[0], a[1] | b[1], a[2] | b[2] | c

    @staticmethod
    def balanced(t):
        "Whether the parentheses of an expression match."
        d = 0
        for c in t:
            d += (c == "(") - (c == ")")
            if d < 0:
                return False
        return not d

    def shape(self, x):
        """Of a variable: the number of its words or elements (0: it has none), and the bits of one (None: not known)."""
        if x not in self.shapes:
            t = re.sub(r"/\*.*?\*/|::|\s+", "", self.decl[x] if x in self.decl else self.m.ctext(x) if x in self.m.mem else "")
            q = re.fullmatch(r"VlWide<(\d+)>", t)
            u = re.fullmatch(r"VlUnpacked<(\w+),(\d+)>", t)
            self.shapes[x] = (int(q.group(1)), 32) if q else (int(u.group(2)), BITS.get(u.group(1))) if u else (0, BITS.get(t))
        return self.shapes[x]

    def cut(self, src, x, y, conds, out):
        """Append the items of the statement s[x:y] under `conds` ((text, reads, value), outermost first)."""
        N, s = self.N, src.s
        q = N.IFP.match(s, x, y)
        R, W = self.effects(src, x, y)
        if not q or len(W) <= 1 or len(conds) > 6:
            it = Item()
            it.conds, it.text, it.w = conds, s[x:y], N.weight(s[x:y])
            it.R, it.W, it.need, it.id = R, W, 0, None
            it.K, it.M, it.old = self.writes(src, x, y)
            for c in conds:
                it.R, it.old = it.R | c[1], it.old | {(a, None) for a in c[1]}
            out.append(it)
            return
        e = src.match(q.end() - 1)
        cond = " ".join(s[q.end():e].split())
        creads = {a for a, _ in self.m.effects("(" + cond + ")")[0]}
        if PURE_CALL.search(re.sub(r"::\w+", "", cond)):
            creads = None
        if creads is None or creads & W or N.weight(cond) > 24:
            self.ntemp += 1
            t = f"__Vglc{self.ntemp}"
            self.decl[t] = "::CData"
            self.cdef[t] = self.norm(cond)
            it = Item()
            it.conds, it.text, it.w = conds, f"vlSelfRef.{t} = (({cond}) ? 1U : 0U);", N.weight(cond)
            it.R, it.W, it.need, it.id = {a for a, _ in self.m.effects("(" + cond + ")")[0]}, {t}, 0, None
            it.K = it.M = {(t, None, None)}
            for c in conds:
                it.R = it.R | c[1]
            it.old = {(a, None) for a in it.R}
            out.append(it)
            cond, creads = f"vlSelfRef.{t}", {t}
        j = N.LEAD.match(s, e + 1, y).end()
        if s[j] == "{":
            k = src.match(j)
            for a, b in src.statements(j + 1, k):
                self.cut(src, a, b, conds + ((cond, frozenset(creads), True),), out)
            j = k + 1
        else:
            a, b = src.statements(j, y)[0]
            self.cut(src, a, b, conds + ((cond, frozenset(creads), True),), out)
            j = b
        q = N.ELSEP.match(s, j, y)
        if q:
            a = q.end()
            neg = conds + ((cond, frozenset(creads), False),)
            if s[a] == "{":
                for c, d in src.statements(a + 1, src.match(a)):
                    self.cut(src, c, d, neg, out)
            else:
                self.cut(src, a, y, neg, out)

    def norm(self, t):
        """Code without what differs between the copies of a statement: the names of temporaries, white space."""
        t = re.sub(r"vlSelfRef\.(__Vglc\d+)\b", lambda q: f"[{self.cdef[q.group(1)]}]", t)
        return re.sub(r"/\*.*?\*/|\s+", "", re.sub(r"\b__Vgl\d+__", "__Vgl__", t), flags=re.S)

    def key(self, it):
        if it.id is None:
            it.id = tuple((self.norm(c), v) for c, _, v in it.conds) + (self.norm(it.text),)
        return it.id

    def back(self, seq, need, bit):
        """Marks the statements of a region that settle the variables `need` (Item.need)."""
        for fn, _, its in reversed(seq):
            if its is None:
                ue, wr, bad, _ = self.m.analyse(fn)
                if bad or not wr.isdisjoint(need):
                    need |= ue
                continue
            for it in reversed(its):
                if not it.W.isdisjoint(need):
                    it.need |= bit
                    need |= it.R

    def keeps(self, v):
        """Whether something that the node writes can keep its old value in some case (a latch), or the node works with an old value."""
        def covered(paths):                              # do these conditions leave no case out?
            if () in paths:
                return True
            if not paths:
                return False
            c = min(paths)[0][0]
            return all(covered({q[1:] for q in paths if q[0] == (c, b)}) for b in (True, False))
        at = collections.defaultdict(lambda: collections.defaultdict(set))   # variable -> (index, mask) -> when it is written
        some, nth = set(), collections.Counter()

        def sure(x, i, m):                               # are these bits written in every case?
            return covered(set().union(*(p for (j, k), p in at[x].items() if j in (None, i) and (k is None or m is not None and not m & ~k))))

        def whole(x, i=None):
            if sure(x, i, None):
                return True
            n, b = self.shape(x)
            if i is None and n:
                return all(whole(x, j) for j in range(n))
            m = 0
            for j, k in list(at[x]):
                if j == i and k is not None and sure(x, i, k):
                    m |= k
            return b is not None and not ~m & (1 << b) - 1
        put = collections.defaultdict(set)               # the words that it writes in some case
        for it in v.its:
            for x, i, _ in it.M:
                put[x].add(i)
        for it in v.its:
            if any(x in put and (i is None or not put[x].isdisjoint((i, None))) and not whole(x, i) for x, i in it.old):
                return True
            path = tuple(((c, tuple(sorted((x, nth[x]) for x in rs if x in nth))), b) for c, rs, b in it.conds)
            for x, i, m in it.K:
                at[x][i, m].add(path)
            some |= it.M
            nth.update(it.W)
        return not all(whole(x, i) if m is None else sure(x, i, m) for x, i, m in some)

    # ---------------------------------------------------------------- statements that stay together
    @staticmethod
    def edges(its):
        """Predecessors of every item: what it reads was written there, or it overwrites what was read or written there."""
        lastw, rds, pred = {}, collections.defaultdict(list), []
        for i, it in enumerate(its):
            pre = set()
            for x in it.R:
                if x in lastw:
                    pre.add(lastw[x])
            for x in it.W:
                if x in lastw:
                    pre.add(lastw[x])
                pre.update(rds[x])
            pre.discard(i)
            pred.append(pre)
            for x in it.W:
                lastw[x] = i
                rds[x] = []
            for x in it.R:
                if lastw.get(x) != i:
                    rds[x].append(i)
        return pred

    def nodes(self, its, twins):
        """Items that write the same variable form one node, together with everything that depends on one and is needed by the other: apart,
        the variable would take a value in between, and its readers would see it change in every cycle. Only if too much lies
        between the two, they stay different values of that variable."""
        n, pred = len(its), self.edges(its)
        up, w, lev = list(range(n)), [q.w for q in its], [0] * n     # the pieces so far: weight, and a level above those of all that come before
        succ, pre = [[] for _ in its], [list(p) for p in pred]

        def find(i):
            while up[i] != i:
                up[i] = up[up[i]]
                i = up[i]
            return i

        def reach(a, to, ok):
            "The pieces that can be reached from the piece a, as far as `ok` says; None if they are many."
            seen, q = {a}, [a]
            while q:
                for x in {find(i) for i in to[q.pop()]}:
                    if x not in seen and ok(x):
                        if len(seen) > REACH:
                            return None
                        seen.add(x)
                        q.append(x)
            return seen
        lastw = {}
        for i, it in enumerate(its):
            for j in pred[i]:
                j = find(j)
                succ[j].append(i)
                lev[i] = max(lev[i], lev[j] + 1)
            for x in it.W:
                a, b = find(lastw.get(x, i)), find(i)
                lastw[x] = i
                if a == b:
                    continue
                to_b = reach(b, pre, lambda x: lev[x] >= lev[a])            # what is on a path from a to b
                between = reach(a, succ, lambda x: x == b or lev[x] < lev[b] if to_b is None else x in to_b)
                if to_b is None and between is not None:
                    between = reach(b, pre, between.__contains__)
                if between is None or len(between) > 2 and sum(w[x] for x in between) > self.between:
                    self.stat["apart"] += 1
                    continue
                r = min(between)
                lev[r] = lev[b]
                for x in between - {r}:
                    up[x] = r
                    w[r] += w[x]
                    succ[r] += succ[x]
                    pre[r] += pre[x]
                q = [r]
                while q:                         # what follows gets a higher level
                    k = q.pop()
                    for x in {find(j) for j in succ[k]} - {k}:
                        if lev[x] <= lev[k]:
                            lev[x] = lev[k] + 1
                            q.append(x)
        mem = collections.defaultdict(list)
        for i in range(n):
            mem[find(i)].append(i)
        out = []
        for r in sorted(mem):
            v = Node()
            v.at, v.its = mem[r], [its[i] for i in mem[r]]
            v.R = set().union(*(q.R for q in v.its))
            v.W = set().union(*(q.W for q in v.its))
            v.w = sum(q.w for q in v.its)
            v.succ, v.npred, v.cl, v.rate, v.sig, v.path = set(), 0, None, 0.0, 0, None
            v.twin = twins and all(self.key(q) in self.settled for q in v.its)
            v.need, v.lazy = 0, False
            for q in v.its:
                v.need |= q.need
            out.append(v)
        self.link(out)
        return out

    def link(self, V):
        """Sets which nodes have to come after each node."""
        at = sorted((i, k) for k, v in enumerate(V) for i in v.at)
        of = {i: it for v in V for i, it in zip(v.at, v.its)}
        for v in V:
            v.succ, v.npred = set(), 0
        for (_, a), pre in zip(at, self.edges([of[i] for i, _ in at])):
            for b in {at[j][1] for j in pre} - {a}:
                if a not in V[b].succ:
                    V[b].succ.add(a)
                    V[a].npred += 1

    def drop(self, V, gone):
        """Without the nodes of the nba region that the ico region has as well, unless they are needed right after the clock edge.
        gone: collects the keys of their statements."""
        by = collections.defaultdict(list)       # who writes a variable
        for v in V:
            v.lazy = not v.need and (v.twin or all(x.startswith("__Vgl") for x in v.W))
            for x in v.W:
                by[x].append(v)
        kept = [v for v in V if not v.lazy]
        while kept:                              # these need the temporaries that they read, and all of what they give only a part of
            v = kept.pop()
            for x in v.W.union(x for x in v.R if x.startswith("__Vgl")):
                for q in by.pop(x, ()):
                    if q.lazy:
                        q.lazy = False
                        kept.append(q)
        for v in V:
            if v.lazy:
                gone.update(map(self.key, v.its))
                self.stat["lazy"] += len(v.its)
        out = [v for v in V if not v.lazy]
        self.link(out)                           # (what is gone may have kept two others in order)
        return out

    # ---------------------------------------------------------------- clusters
    def path(self, name):
        """Instance path of a member's hierarchical name (a tuple), or None."""
        i = name.find(self.top)
        return tuple(name[i + len(self.top):].split("__DOT__")[:-1]) if i >= 0 else None

    def estimate(self, V):
        """Sets how often, and in which cycles, something that a node reads changes. For a variable that the trace does not
        know (a temporary of Verilator's) it is what holds for the node that writes it (V is in the order of the data flow)."""
        def top(rs):
            return tuple(map(max, zip(self.zero, *rs)))
        for v in V:
            v.rate = top([(self.rates if x in v.W else self.est).get(x, self.zero) for x in v.R])
            for x in v.R:
                v.sig |= (self.sigs if x in v.W else self.esig).get(x, 0)
            for x in v.W:
                if x not in self.rates:
                    self.est[x] = top([v.rate, self.est.get(x, self.zero)])
                    self.esig[x] = v.sig | self.esig.get(x, 0)

    def cluster(self, V):
        """Sets the cluster of every node: one of `together` if something that it reads changed in the trace, else one of the
        instance tree."""
        for v in reversed(V):                    # (a temporary goes with what reads it)
            if v.twin and all(x.startswith("__Vgl") for x in v.W):
                v.twin = all(V[j].twin for j in v.succ if not v.W.isdisjoint(V[j].R | V[j].W))
        hot = collections.defaultdict(list)
        for v in V:
            if v.sig or max(v.rate) >= self.busy:
                v.cl, v.sig = (HOT,), v.sig or (1 << self.ncyc) - 1
                hot[v.twin, v.need].append(v)
                continue
            ps = [p for p in map(self.path, v.W) if p is not None]
            if ps:
                a, b = min(ps), max(ps)
                n = 0
                while n < len(a) and n < len(b) and a[n] == b[n]:
                    n += 1
                v.path = a[:n]
        for c, vs in hot.items():
            self.together((HOT, *c), vs)
        # quiet temporaries: to the first quiet node that uses them
        for v in reversed(V):
            if v.cl is None and v.path is None:
                us = [V[j] for j in sorted(v.succ) if V[j].cl is None and V[j].path is not None and V[j].R & v.W]
                v.path = us[0].path if us else ()
        own, sub, kids = collections.Counter(), collections.Counter(), collections.defaultdict(set)
        for v in V:
            if v.cl is None:
                own[v.path] += v.w
                for n in range(len(v.path) + 1):
                    sub[v.path[:n]] += v.w
                    if n:
                        kids[v.path[:n - 1]].add(v.path[:n])
        root = {}

        def walk(p):
            if sub[p] <= self.maxw or not kids[p]:
                root[p] = p
                return
            root[p] = p + ("",)                  # its own statements; its small children: several share a cluster
            bin_, room = None, 0
            for q in sorted(kids[p], key=lambda q: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", q[-1])]):
                if sub[q] > self.maxw // 2:
                    walk(q)
                    continue
                if sub[q] > room:
                    bin_, room = p + ("", q[-1]), self.maxw
                root[q] = bin_
                room -= sub[q]
        walk(())
        size = collections.Counter()
        for v in V:
            if v.cl is None:
                q = v.path
                while q not in root:
                    q = q[:-1]
                c = ("q", v.twin, v.need) + root[q]
                v.cl = (*c, size[c] // self.maxw)        # (the statements of one instance can be many)
                size[c] += v.w

    def gain(self, w, p, w2, p2, both):
        """What it costs per recorded cycle that two sets of statements run whenever one of them has to (weights; cycles in which
        each of them and one of them has to), less what one function saves against two."""
        return OP * (w * (both - p) + w2 * (both - p2)) - self.call * (p + p2 - both)

    def words(self, x):
        """Size of a variable in words (a memory: as one, what is written there is not compared)."""
        n, _ = self.shape(x)
        return n if 0 < n <= 64 else 1

    def together(self, c, vs):
        """Clusters of statements: those that have to run in the same cycles go together, and others as long as running them in
        vain costs less than one more function and the values that one computes for the other, which have to be stored and
        compared. Greedy: always the pair that gains most."""
        by = collections.defaultdict(list)
        for v in vs:
            by[v.sig].append(v)
        at = sorted(by.items(), key=lambda q: (-q[0].bit_count() * sum(v.w for v in q[1]), q[0]))
        S, W, M = [], [], []                     # signature, weight and members
        for s, q in at:
            w, p = sum(v.w for v in q), s.bit_count()
            if len(S) >= CENTERS:                # the light ones join at once
                k = min(range(CENTERS), key=lambda k: self.gain(w, p, W[k], S[k].bit_count(), (S[k] | s).bit_count()))
                S[k], W[k], M[k] = S[k] | s, W[k] + w, M[k] + q
            else:
                S.append(s)
                W.append(w)
                M.append(list(q))
        P, live, best = [s.bit_count() for s in S], set(range(len(S))), {}
        src = {x: i for i, q in enumerate(M) for v in q for x in v.W}
        out = [collections.Counter() for _ in M]         # how many words each one computes for each other one
        for i, q in enumerate(M):
            for x in set().union(*(v.R for v in q)):
                if src.get(x, i) != i:
                    out[src[x]][i] += self.words(x)

        def price(i, j):
            return self.gain(W[i], P[i], W[j], P[j], (S[i] | S[j]).bit_count()) - self.give * (P[i] * out[i][j] + P[j] * out[j][i])

        def look(i):
            best[i] = min(((price(i, j), j) for j in live if j != i), default=(0, -1))
        for i in live:
            look(i)
        while live:
            i = min(live, key=lambda i: (best[i][0], i))
            g, j = best[i]
            if g >= 0:
                break
            S[i], W[i], M[i] = S[i] | S[j], W[i] + W[j], M[i] + M[j]
            P[i] = S[i].bit_count()
            live.discard(j)
            out[i].update(out[j])
            for k in live:
                if j in out[k]:
                    out[k][i] += out[k].pop(j)
            del out[i][i]
            for k in live:
                if k == i or best[k][1] in (i, j):
                    look(k)
                else:
                    best[k] = min(best[k], (price(i, k), i))
        for i in live:
            for v in M[i]:
                v.cl = (*c, i)

    # ---------------------------------------------------------------- order
    def order(self, V):
        """Runs of nodes: a topological order that stays in a cluster as long as something in it is ready, and there with the
        statements that share a condition, which then need one if (see emit)."""
        npred = [v.npred for v in V]
        ready, left = collections.defaultdict(set), collections.Counter()
        for i, v in enumerate(V):
            left[v.cl] += v.w + 1
            if not npred[i]:
                ready[v.cl].add(i)
        size = {}                                # cluster -> weight that can run now without leaving it

        def closure(c):
            q, need, w = list(ready[c]), {}, 0
            while q:
                i = q.pop()
                w += V[i].w + 1
                for j in V[i].succ:
                    if V[j].cl == c:
                        need[j] = need.get(j, npred[j]) - 1
                        if not need[j]:
                            q.append(j)
            return w
        runs, done = [], 0
        while done < len(V):
            for c in ready:
                if ready[c] and c not in size:
                    size[c] = closure(c)
            cs = [c for c in ready if ready[c]]
            full = [c for c in cs if size[c] >= left[c]]
            if full:
                c = min(full, key=lambda c: min(ready[c]))
            else:
                c = max(cs, key=lambda c: (size[c] / left[c], -min(ready[c])))
            run, h, last, todo = [], collections.defaultdict(list), (), set()

            def put(i):                          # under every condition that opens its first statement, and under none
                p = tuple(q[0] for q in V[i].its[0].conds)
                for k in range(len(p) + 1):
                    heapq.heappush(h[p[:k]], i)
                todo.add(i)
            for i in ready[c]:
                put(i)
            ready[c] = set()
            size.pop(c, None)
            while todo:                          # next: what shares most conditions with the last statement, then the first one
                k = len(last)
                while True:
                    q = h[last[:k]]
                    while q and q[0] not in todo:
                        heapq.heappop(q)
                    if q:
                        break
                    k -= 1
                i = heapq.heappop(q)
                todo.discard(i)
                last = tuple(q[0] for q in V[i].its[-1].conds)
                run.append(i)
                left[c] -= V[i].w + 1
                for j in V[i].succ:
                    npred[j] -= 1
                    if V[j].cl != c:
                        size.pop(V[j].cl, None)
                    if not npred[j]:
                        if V[j].cl == c:
                            put(j)
                        else:
                            ready[V[j].cl].add(j)
            done += len(run)
            runs.append((c, run))
        return self.join(V, runs)

    def join(self, V, runs):
        """Neighbouring runs become one function where that costs less than two. Quiet ones do if both are small."""
        L = []                                   # [cluster, nodes, weight, the cycles in which it has to run, their number]
        for c, r in runs:
            s = 0
            for i in r:
                s |= V[i].sig
            L.append([c, list(r), sum(V[i].w for i in r), s, max(s.bit_count(), 0 if c[0] == HOT else max(max(V[i].rate) for i in r) * self.ncyc),
                      set().union(*(V[i].R for i in r)), set().union(*(V[i].W for i in r))])

        def cost(a, b):
            if a[0][2] != b[0][2]:               # (other phases need it)
                return 1
            if a[0][0] != HOT and b[0][0] != HOT:
                return -1 if a[0] == b[0] or a[2] < self.minw and b[2] < self.minw else 1
            return self.gain(a[2], a[4], b[2], b[4], max((a[3] | b[3]).bit_count(), a[4], b[4])) - self.keep * self.ncyc - self.give * a[4] * sum(map(self.words, a[6] & b[5]))
        price = [cost(a, b) for a, b in zip(L, L[1:])]
        while price:
            k = min(range(len(price)), key=price.__getitem__)
            if price[k] >= 0:
                break
            a, b = L[k], L.pop(k + 1)
            if (b[0][0] == HOT, b[2] * b[4]) > (a[0][0] == HOT, a[2] * a[4]):
                a[0] = b[0]
            a[1] += b[1]
            a[2] += b[2]
            a[3] |= b[3]
            a[4] = max(a[3].bit_count(), a[4], b[4])
            a[5] |= b[5]
            a[6] |= b[6]
            price[k:k + 2] = [cost(a, L[k + 1])] if k + 1 < len(L) else []
            if k:
                price[k - 1] = cost(L[k - 1], a)
        return [q[:3] + q[4:5] for q in L]

    # ---------------------------------------------------------------- output
    def emit(self, its):
        """Text of a run; statements that follow each other under the same condition share one if."""
        L = []

        def go(v, k, ind):
            i = 0
            while i < len(v):
                if len(v[i].conds) == k:
                    L.append(ind + v[i].text)
                    i += 1
                    continue
                c, reads, _ = v[i].conds[k]
                a, b, W = [], [], set()
                while i < len(v) and len(v[i].conds) > k and v[i].conds[k][0] == c and not W & reads:
                    (a if v[i].conds[k][2] else b).append(v[i])
                    W |= v[i].W
                    i += 1
                if a:
                    L.append(ind + f"if ({c}) {{")
                    go(a, k + 1, ind + "    ")
                    if b:
                        L.append(ind + "} else {")
                        go(b, k + 1, ind + "    ")
                else:
                    L.append(ind + f"if (!({c})) {{")
                    go(b, k + 1, ind + "    ")
                L.append(ind + "}")
        go(its, 0, "    ")
        return "\n".join(L) + "\n"

    def run(self):
        """Regroup the ico and nba regions of the model; False if there is nothing to regroup."""
        m, N = self.m, self.N
        L = m.lists()
        every = collections.Counter(fn for r in N.REGIONS for fn in L[r][0])
        self.log = []                            # per group: name, cluster, size, weight that runs per cycle
        A, seqs, nf = {}, {}, 0
        for r in ("eval_ico", "eval_nba"):       # [(None, guard, statements) or (function, guard, None)]
            calls, guards, _ = L[r]
            if r == "eval_ico":                  # (the gate runs what is behind the changed inputs, Verilator's guards or not)
                guards = [None] * len(calls)
            if guards is None or not calls:
                continue
            for fn in dict.fromkeys(calls):
                A[fn] = every[fn] == 1 and not m.analyse(fn)[2]
            seqs[r], i = [], 0
            while i < len(calls):
                if not A[calls[i]]:
                    seqs[r].append((calls[i], guards[i], None))
                    i += 1
                    continue
                j, its = i, []
                while j < len(calls) and A[calls[j]] and guards[j] == guards[i]:
                    its += self.items(calls[j], nf)
                    nf += 1
                    j += 1
                seqs[r].append((None, guards[i], its))
                i = j
        phased = m.phased(L)
        if phased:
            must = m.always(L)
            for a, ports in enumerate(m.asks["comb"]):
                self.back(seqs.get("eval_ico", ()), set(ports) | must, 1 << a)
            self.back(seqs.get("eval_nba", ()), set(m.asks["edge"]) | must, 1)
        texts, lists, twins, gone, ico, work = [], {}, {}, set(), [], {}
        for r, seq in seqs.items():
            for i, (_, _, its) in enumerate(seq):
                if its is None:
                    continue
                V = work[r, i] = self.nodes(its, r == "eval_nba")
                self.stat["statements"] += len(its)
                if r == "eval_ico":
                    self.settled.update(map(self.key, its))
                else:
                    if phased:
                        V = work[r, i] = self.drop(V, gone)
                    for v in V:
                        v.need = 0
        for _ in range(2):                       # (each region reads temporaries that the other one writes)
            for V in work.values():
                self.estimate(V)
        for r, seq in seqs.items():
            ncalls, nguards = [], []
            for i, (f0, guard, its) in enumerate(seq):
                if its is None:
                    ncalls.append(f0)
                    nguards.append(guard)
                    continue
                V = work[r, i]
                self.cluster(V)
                for c, run, w, often in self.order(V):
                    fn = f"{r[5:]}_group__{len(texts)}"
                    texts.append([x for q in run for x in V[q].its])
                    self.log.append((fn, c, w, max(sum(V[q].w * min(1.0, V[q].rate[i]) for q in run) for i in range(len(self.zero)))))
                    if often >= self.busy * self.ncyc:
                        m.busy.add(fn)
                    if r == "eval_ico":
                        ico.append(len(texts) - 1)
                        m.parts[fn] = [(V[q].R, V[q].W, self.keeps(V[q])) for q in run]
                    elif all(V[q].twin for q in run):
                        twins[fn] = {x for q in run for x in V[q].R | V[q].W}
                    ncalls.append(fn)
                    nguards.append(guard)
            lists[r] = (ncalls, nguards)
        if not texts:
            return False
        # temporaries of one function are locals again, the others become members
        used = collections.defaultdict(set)
        body = [self.emit(t) for t in texts]
        for g, t in enumerate(body):
            for x in set(TEMP.findall(t)):
                used[x].add(g)
        local = collections.defaultdict(list)
        for x, gs in used.items():
            if len(gs) == 1:
                local[next(iter(gs))].append(x)
            else:
                m.mem[x] = dict(line=f"    {self.decl[x]} {x};", size=N.ctype(self.decl[x]), port=None)
        shared = sorted(x for x, gs in used.items() if len(gs) > 1)
        for x in shared:
            q = re.search(r"VlWide<(\d+)>", self.decl[x])
            if q and not self.decl[x].strip().startswith(("VlUnpacked", "::VlUnpacked")):
                m.words[x] = int(q.group(1))
        a, b = m.region
        add = "".join(m.mem[x]["line"] + "\n" for x in shared)
        m.h = m.h[:b] + add + m.h[b:]
        m.region = (a, b + len(add))
        for g, t in enumerate(body):
            if local[g]:
                mine = set(local[g])
                t = TEMP.sub(lambda q: q.group(1) if q.group(1) in mine else q.group(0), t)
            m.F[self.log[g][0]] = dict(file=None, ret="void", bstart=0, inline=True, body=(
                f"    {m.V}__Syms* const __restrict vlSymsp VL_ATTR_UNUSED = vlSelf->vlSymsp;\n    {PRO}" +
                "".join(f"    {self.decl[x]} {x};\n" for x in sorted(local[g])) + t))
        m.regrouped = lists
        m.replaced = {fn for fn in A if A[fn]}
        # A region has temporaries of its own, and one that functions share goes stale when the other region runs. Then it can
        # get its old value again, and who reads it is not told, although the other region has overwritten what they compute
        # from it with something else. So these readers have to hear of the changes in the other region themselves.
        nba = sorted(set(range(len(texts))) - set(ico))

        def writes(gs, *regions):
            "What these functions and the others in these regions write."
            return set().union(*(it.W for g in gs for it in texts[g]), *(m.analyse(fn)[1] for r in regions for fn in L[r][0] if not A.get(fn)))

        def stale(gs, changed):
            "The shared temporaries of these functions that depend on one of the variables `changed`."
            dep = set()
            for g in gs:
                for it in texts[g]:
                    if not it.R.isdisjoint(changed) or not it.R.isdisjoint(dep):
                        dep |= {x for x in it.W if x.startswith("__Vgl")}
            return dep & set(shared)
        own = stale(nba, writes(ico, "eval_ico") | {x for x, v in m.mem.items() if v["port"] == "IN"})
        m.twins = {fn for fn, rw in twins.items() if not rw & own}
        self.stat["twins"] = len(m.twins)
        # Statements of the ico region that nothing in the nba region stands in for: those that were taken out there, what
        # computes a temporary for them or for other functions, and what reads one of either
        late = set(shared)
        loose = stale(ico, writes(nba, "eval_act", "eval_nba")).union(*(it.W for g in ico for it in texts[g] if self.key(it) in gone))
        for g in reversed(ico):
            xs = set()
            for it in reversed(texts[g]):
                if self.key(it) in gone or not it.W.isdisjoint(late) or not it.R.isdisjoint(loose):
                    self.stat["again"] += it.W.isdisjoint(late) and self.key(it) not in gone
                    xs |= it.R | it.W
                    late |= {x for x in it.R if x.startswith("__Vgl")}
            xs &= set(m.mem)
            if xs:
                m.lazy[self.log[g][0]] = xs
        m.rates = {x: max(r) for x, r in self.est.items()}
        self.stat.update(functions=sum(len(L[r][0]) for r in lists), groups=sum(len(c) for c, _ in lists.values()), promoted=len(shared))
        return True
