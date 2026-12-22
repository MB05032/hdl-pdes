#!/usr/bin/env python3
"""Cut the logic of a Verilator 5 model into functions by activity and design instance, for change gating
(tools/nbagate.py).

Verilator emits the logic of a clock domain as a few long functions, in an order that follows the data flow and mixes
all instances of the partition; it also merges `if (reset)` statements of thousands of flip-flops into one. A gate that
runs whole functions then evaluates 10,000 statements because one input of one of them changed. This pass cuts the
functions of the nba region into statements and puts them together again:

  * Consecutive calls under the same trigger guard form one sequence of statements. An if/else that writes more than
    one variable is cut into one statement per statement of its branches (the condition is kept in a temporary if the
    branches change what it reads).
  * Two statements keep their order if one writes what the other reads or writes (whole members and locals; array
    elements count as the array). Statements that write the same variable stay together: apart, the variable would take
    a value in between, and its readers would see it change in every cycle.
  * A statement that reads a busy variable (one that changes in more than BUSY of the cycles, as measured in a trace) has
    to run nearly always. All of these go into the same functions, in Verilator's order (with several workloads: all
    that are busy in the same ones). The others belong to the instance of the variables they write; the instance tree is
    cut into clusters of bounded size.
  * A list scheduler emits the statements in an order that the dependencies allow, in as few runs per cluster as it
    can. Every run becomes a function. Locals used by more than one become members.

The original functions stay for ungated evaluation (`__VgOn` = 0).
"""
import collections
import heapq
import os
import re

MAXW, MINW = 700, 80            # largest cluster and smallest function (variables and operators, 0.6 TSC cycles each)
BUSY = 0.1                       # changes per cycle from which on a variable is busy
PRO = "auto& vlSelfRef = std::ref(*vlSelf).get();\n"
LOCAL = re.compile(r"((?:::)?(?:VlWide<\d+>|VlUnpacked<.*>|[CSIQE]Data|double|float)\s*(?:/\*[^*]*\*/)?)\s*(\w+)\s*;", re.S)
IDENT = re.compile(r"(?<![\w.])[A-Za-z_]\w*")
TEMP = re.compile(r"vlSelfRef\.(__Vgl(?:c\d+|\d+__\w+))\b")
PURE_CALL = re.compile(r"\b(?!VL_)(\w+)\(")
HOT = "hot"


class Item:
    __slots__ = ("conds", "text", "R", "W", "w")         # conditions ((text, reads, value)), reads, writes, size


class Node:
    __slots__ = ("its", "R", "W", "w", "cl", "succ", "npred", "rate", "path")   # statements that stay together


class Regroup:
    def __init__(self, m, N, rates, busy=float(os.environ.get("HDLPDES_BUSY", BUSY)), maxw=int(os.environ.get("HDLPDES_MAXW", MAXW)), minw=int(os.environ.get("HDLPDES_MINW", MINW))):
        """rates: {member: (changes per cycle, in each workload)}"""
        self.m, self.N, self.rates, self.busy, self.maxw, self.minw = m, N, rates, busy, maxw, minw
        self.zero = (0.0,) * len(next(iter(rates.values())))
        self.est = dict(rates)                   # ... and estimates for the other members
        self.ntemp = 0
        self.decl = {}                           # promoted-local candidates: name -> C++ type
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
        st = src.statements(0, len(b))
        loc = {}
        n = 0
        for x, y in st:                          # (declarations come first)
            q = LOCAL.fullmatch(b[x:y])
            if not q:
                break
            loc[q.group(2)] = q.group(1)
            n += 1
        for x, y in st[n:]:
            if LOCAL.fullmatch(b[x:y]):
                raise ValueError(f"{fn}: declaration among statements")
        if loc:
            for q, t in loc.items():
                self.decl[f"__Vgl{k}__{q}"] = t
            lo = st[n][0] if n < len(st) else len(b)
            b = IDENT.sub(lambda q: f"vlSelfRef.__Vgl{k}__{q.group(0)}" if q.group(0) in loc else q.group(0), b[lo:])
            src = N.Src(b)
            st = src.statements(0, len(b))
            n = 0
        out = []
        for x, y in st[n:]:
            self.cut(src, x, y, (), out)
        return out

    def effects(self, src, x, y):
        """(members read, members written) by the statement s[x:y]"""
        lv, R, W = [], set(), set()
        src.leaves(x, y, False, lv)
        for a, b, guarded, cond in lv:
            r, k, w = self.N.effects(src.s[a:b])
            R.update(q for q, _ in r)
            W |= w
        return R, W

    def cut(self, src, x, y, conds, out):
        """Append the items of the statement s[x:y] under `conds` ((text, reads, value), outermost first)."""
        N, s = self.N, src.s
        q = N.IFP.match(s, x, y)
        R, W = self.effects(src, x, y)
        if not q or len(W) <= 1 or len(conds) > 6:
            it = Item()
            it.conds, it.text, it.w = conds, s[x:y], N.weight(s[x:y])
            it.R, it.W = R, W
            for c in conds:
                it.R = it.R | c[1]
            out.append(it)
            return
        e = src.match(q.end() - 1)
        cond = " ".join(s[q.end():e].split())
        creads = {a for a, _ in N.effects("(" + cond + ")")[0]}
        if PURE_CALL.search(re.sub(r"::\w+", "", cond)):
            creads = None
        if creads is None or creads & W or N.weight(cond) > 24:
            self.ntemp += 1
            t = f"__Vglc{self.ntemp}"
            self.decl[t] = "::CData"
            it = Item()
            it.conds, it.text, it.w = conds, f"vlSelfRef.{t} = (({cond}) ? 1U : 0U);", N.weight(cond)
            it.R, it.W = {a for a, _ in N.effects("(" + cond + ")")[0]}, {t}
            for c in conds:
                it.R = it.R | c[1]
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

    def nodes(self, its):
        """Items that write the same variable form one node, unless something in between depends on one and is needed by the
        other: then they are different values of that variable."""
        n, pred = len(its), self.edges(its)
        up = list(range(n))

        def find(i):
            while up[i] != i:
                up[i] = up[up[i]]
                i = up[i]
            return i
        lastw, reader = {}, {}
        for i, it in enumerate(its):
            for x in it.W:
                j = lastw.get(x)
                if j is not None and reader.get(x, -1) <= j:     # (nobody has read the value in between)
                    a, b = find(i), find(j)
                    up[max(a, b)] = min(a, b)
                lastw[x] = i
            for x in it.R:
                reader[x] = i
        for _ in range(50):                      # nodes on a cycle fall apart again
            succ = collections.defaultdict(set)
            for i in range(n):
                a = find(i)
                for j in pred[i]:
                    b = find(j)
                    if a != b:
                        succ[b].add(a)
            bad = self.cyclic(n, succ, find)
            if not bad:
                break
            self.stat["split again"] += len(bad)
            grp = collections.defaultdict(list)
            for i in range(n):
                grp[find(i)].append(i)
            for r in bad:
                for i in grp[r]:
                    up[i] = i
        else:
            raise ValueError("cannot order the statements")
        mem = collections.defaultdict(list)
        for i in range(n):
            mem[find(i)].append(i)
        ix = {r: k for k, r in enumerate(sorted(mem))}
        out = []
        for r in sorted(mem):
            v = Node()
            v.its = [its[i] for i in mem[r]]
            v.R = set().union(*(q.R for q in v.its))
            v.W = set().union(*(q.W for q in v.its))
            v.w = sum(q.w for q in v.its)
            v.succ, v.npred, v.cl, v.rate, v.path = set(), 0, None, 0.0, None
            out.append(v)
        for r, to in succ.items():
            for a in to:
                if ix[a] not in out[ix[r]].succ:
                    out[ix[r]].succ.add(ix[a])
                    out[ix[a]].npred += 1
        return out

    @staticmethod
    def cyclic(n, succ, find):
        """Roots of merged nodes that lie on a cycle."""
        deg = collections.Counter()
        roots = {find(i) for i in range(n)}
        for a, to in succ.items():
            for b in to:
                deg[b] += 1
        q, seen = [r for r in roots if not deg[r]], 0
        while q:
            a = q.pop()
            seen += 1
            for b in succ.get(a, ()):
                deg[b] -= 1
                if not deg[b]:
                    q.append(b)
        if seen == len(roots):
            return []
        left = {r for r in roots if deg[r]}
        # (what is only behind a cycle: remove from the far end)
        pre = collections.defaultdict(set)
        out = {a: {b for b in succ.get(a, ()) if b in left} for a in left}
        for a in left:
            for b in out[a]:
                pre[b].add(a)
        q = [a for a in left if not out[a]]
        while q:
            b = q.pop()
            left.discard(b)
            for a in pre[b]:
                out[a].discard(b)
                if not out[a] and a in left:
                    q.append(a)
        cnt = collections.Counter(find(i) for i in range(n))
        return [r for r in left if cnt[r] > 1]

    # ---------------------------------------------------------------- clusters
    def path(self, name):
        """Instance path of a member's hierarchical name (a tuple), or None."""
        i = name.find(self.top)
        return tuple(name[i + len(self.top):].split("__DOT__")[:-1]) if i >= 0 else None

    def cluster(self, V):
        """Sets the cluster of every node: (HOT, the workloads) if it reads a busy variable, else one of the instance tree."""
        def top(rs):
            return tuple(map(max, zip(self.zero, *rs)))
        for v in V:                              # (in Verilator's order: an unknown rate is the largest one behind it)
            v.rate = top([(self.rates if x in v.W else self.est).get(x, self.zero) for x in v.R])
            for x in v.W:
                if x not in self.rates:
                    self.est[x] = top([v.rate, self.est.get(x, self.zero)])
        for v in V:
            if max(v.rate) >= self.busy:
                v.cl = (HOT, tuple(r >= self.busy for r in v.rate))
                continue
            ps = [p for p in map(self.path, v.W) if p is not None]
            if ps:
                a, b = min(ps), max(ps)
                n = 0
                while n < len(a) and n < len(b) and a[n] == b[n]:
                    n += 1
                v.path = a[:n]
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
        for v in V:
            if v.cl is None:
                q = v.path
                while q not in root:
                    q = q[:-1]
                v.cl = ("q",) + root[q]

    # ---------------------------------------------------------------- order
    def order(self, V):
        """Runs of nodes: a topological order that stays in a cluster as long as something in it is ready."""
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
            full = [c for c in cs if c[0] != HOT and size[c] >= left[c]]
            if full:
                c = min(full, key=lambda c: min(ready[c]))
            else:
                c = max([c for c in cs if c[0] == HOT] or cs, key=lambda c: (size[c] / left[c], -min(ready[c])))
            run, h = [], list(ready[c])
            heapq.heapify(h)
            ready[c] = set()
            size.pop(c, None)
            while h:
                i = heapq.heappop(h)
                run.append(i)
                left[c] -= V[i].w + 1
                for j in V[i].succ:
                    npred[j] -= 1
                    if V[j].cl != c:
                        size.pop(V[j].cl, None)
                    if not npred[j]:
                        if V[j].cl == c:
                            heapq.heappush(h, j)
                        else:
                            ready[V[j].cl].add(j)
            done += len(run)
            runs.append((c, run))
        # runs that are too small to be worth a gate join a neighbour, a busy one if there is one
        out = []
        for c, r in runs:
            w = sum(V[i].w for i in r)
            q = out[-1] if out else None
            hot, qhot, small = c[0] == HOT, q and q[0][0] == HOT, q and q[2] < self.minw
            if q and (c == q[0] or (small or qhot and w < self.minw if hot else w < self.minw and (small or qhot))):
                if (hot, w) > (qhot, q[2]):
                    q[0] = c
                q[1].extend(r)
                q[2] += w
            else:
                out.append([c, list(r), w])
        return out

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
        """Regroup the nba region of the model; False if it is not a plain list of guarded calls."""
        m, N = self.m, self.N
        L = m.lists()
        calls, guards, _ = L["eval_nba"]
        if guards is None or not calls:
            return False
        A = {}
        for fn in dict.fromkeys(calls):
            ue, wr, bad, _ = m.analyse(fn)
            A[fn] = not bad and calls.count(fn) == 1 and fn not in L["eval_ico"][0] and fn not in L["eval_act"][0]
        ncalls, nguards, texts, k = [], [], [], 0
        i = 0
        self.log = []
        while i < len(calls):
            if not A[calls[i]]:
                ncalls.append(calls[i])
                nguards.append(guards[i])
                i += 1
                continue
            j, its = i, []
            while j < len(calls) and A[calls[j]] and guards[j] == guards[i]:
                its += self.items(calls[j], j)
                j += 1
            V = self.nodes(its)
            self.cluster(V)
            runs = self.order(V)
            self.stat["statements"] += len(its)
            for c, run, w in runs:
                texts.append([x for q in run for x in V[q].its])
                self.log.append((k, c, w, max(sum(V[q].w * min(1.0, V[q].rate[i]) for q in run) for i in range(len(self.zero)))))
                ncalls.append(f"nba_group__{k}")
                nguards.append(guards[i])
                k += 1
            i = j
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
            m.F[f"nba_group__{g}"] = dict(file=None, ret="void", bstart=0, inline=True, body=(
                f"    {m.V}__Syms* const __restrict vlSymsp VL_ATTR_UNUSED = vlSelf->vlSymsp;\n    {PRO}" +
                "".join(f"    {self.decl[x]} {x};\n" for x in sorted(local[g])) + t))
        m.nba = (ncalls, nguards)
        m.replaced = {fn for fn in A if A[fn]}
        m.busy = {f"nba_group__{g}" for g, (_, c, _, _) in enumerate(self.log) if c[0] == HOT}
        m.rates = {x: max(r) for x, r in self.est.items()}
        self.stat.update(functions=len(calls), groups=len(ncalls), promoted=len(shared))
        return True
