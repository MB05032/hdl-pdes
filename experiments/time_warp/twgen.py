"""Time Warp runtime for a split: twgen.py SPLIT.pkl OUT_DIR   (SPLIT.pkl: written by analyse.py)
Reuses the split's compiled partitions (plus hooked copies of a few files) and its schedule;
replaces the stepper by one that can run ahead on predicted messages (tw_core.h).
Writes OUT_DIR/Vtw, and OUT_DIR/Vtw0 with the plain models (no undo-log hooks), which can only wait."""
import sys, os, re, pickle, collections, subprocess, glob
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(os.path.dirname(os.path.dirname(HERE)), "tools")]
import gsplit, hookmodel  # noqa: E402
INC = gsplit.VINC

def load(pkl):
    d = pickle.load(open(pkl, "rb"))
    sp = object.__new__(gsplit.Split)
    sp.__dict__.update(d["attrs"])
    sp._la = {}
    return sp, d["sched"], d["runtime"], d["la"]

def big_members(hdr):
    """members over 2 KB (memories, constant tables): not compared, their writes are logged"""
    out = []
    base = {"CData": 1, "SData": 2, "IData": 4, "QData": 8}
    for m in re.finditer(r"^\s*(?:alignas\(\d+\)\s*)?((?:::)?VlUnpacked<.*>)(?:/\*[^*]*\*/)?\s+(\w+);", hdr, re.M):
        ty = re.sub(r"/\*.*?\*/", "", m[1]).replace("::", "")
        dims = [int(x) for x in re.findall(r",\s*(\d+)\s*>", ty)]
        w = re.search(r"VlWide<(\d+)>", ty)
        e = 4 * int(w[1]) if w else next(v for k, v in base.items() if k in ty)
        for x in dims:
            e *= x
        if e > 2048:
            out.append(m[2])
    return out

def stepper(sp, p, sched, rt):
    chans = sp.chans
    pn_ = lambda pn: sp.pname[(p, pn)]  # noqa: E731
    ins = [(ci, ch) for ci, ch in enumerate(chans) if ch["dst"] == p]
    outs = [(ci, ch) for ci, ch in enumerate(chans) if ch["src"] == p]
    nw = lambda ch: max(1, (ch["bits"] + 63) // 64)  # noqa: E731
    clocks = sorted({(r[4], r[1]) for r in sp.pin[p] if r[0] == "clock"})
    pis = [r for r in sp.pin[p] if r[0] == "pi"]
    rst = [r for r in sp.pin[p] if r[0] == "reset"]
    consts = [r for r in sp.pin[p] if r[0] == "const"]
    ev = {sp.clocks.index(c) for c, _ in clocks} | {sp.dom[r[4]] for r in pis}
    if rst:
        ev.add(0)
    Z = (0, 0)
    ckin, latchin = sp.ckin[p], sp.latchin[p]
    eck = {ci: (chans[ci]["phase"][0] + lo, 0) for ci, (lo, hi) in ckin.items()}
    extra = collections.defaultdict(lambda: {"outs": [], "ck": [], "latch": []})
    for j, (ci, ch) in enumerate(outs):
        if ch["phase"] > Z:
            extra[ch["phase"]]["outs"].append((j, ci, ch))
    for ci, P in eck.items():
        if P > Z:
            extra[P]["ck"].append(ci)
    for ci in latchin:
        P = (chans[ci]["phase"][0], chans[ci]["phase"][1] + 1)
        if ci in eck and eck[ci] > P:
            continue
        if P > Z:
            extra[P]["latch"].append(ci)
    plain = [(j, ci, ch) for j, (ci, ch) in enumerate(outs) if ch["phase"] <= Z]
    levels = sorted(extra)
    kinds = {P: (kind, need) for P, kind, need in sched}
    mn = sp.cls[p]
    body = rt[rt.index(f"struct S{p} final"):]
    body = body[:body.index("\n};\n")]
    self_of = {ci: i for i, (ci, ch) in enumerate(ins) if ch["src"] == p}
    aws = sum(nw(ch) for _, ch in ins)
    hdr = open(os.path.join(sp.dir, f"obj_{mn}", f"V{mn}___024root.h")).read()
    gated = "__VgShadow" in hdr
    R = f"V{mn}___024root"
    L = [f"struct T{p} final : Tw<{R}, {len(ins)}, {len(outs)}, {aws}> {{",
         "  VerilatedContext ctx;", f"  V{mn} top{{&ctx}};"]
    L.append(f"  T{p}() {{ me = {p};")
    o = 0
    for i, (ci, ch) in enumerate(ins):
        L.append(f"    chan({i}, {ci}, {nw(ch)}, {int(ch['src'] == p)}, {ch['src']}); awo[{i}] = {o}; z.lh[{i}] = -2;")
        o += nw(ch)
    for j, (ci, ch) in enumerate(outs):
        L.append(f"    ochan({j}, {ci}, {nw(ch)}, {self_of.get(ci, -1)}, {ch['dst']});")
    for r in consts:
        for lo in range(0, r[3], 64):
            n = min(64, r[3] - lo)
            L.append(f'    wr(top.{pn_(r[1])}, {r[2] + lo}, {n}, {"~0ull" if r[4] else "0"});')
    # (the hooks need a log while the model settles)
    nb = open(os.path.join(sp.dir, f"obj_{mn}", f"{R}__nbagate.cpp")).read() if gated else ""
    in4 = int(re.search(r"NG_IN4 = (\d+)", nb)[1]) if gated else 0
    first = re.search(r"constexpr size_t NG_BASE = offsetof\(Root, (\w+)\);", nb)[1] if gated else None
    bigs = big_members(hdr)
    L.append("    if (twNet) netSetup();")
    L += [f"    const bool g_ = {'ngOn(%d) != 0' % p if gated else 'false'};"]
    if gated:
        L.append("    top.rootp->__VgOn = g_;")
    big = ", ".join(f"{{(uint32_t)offsetof({R}, {b}), (uint32_t)(offsetof({R}, {b}) + sizeof({R}::{b}))}}" for b in bigs)
    a_ba = f"(uint32_t)offsetof({R}, {first})" if gated else "0"
    a_in = f"(uint32_t)offsetof({R}, {first}) + {32 * in4}" if gated else "0"
    a_en = f"(uint32_t)offsetof({R}, __VgShadow)" if gated else "0"
    L += [f"    setup(top.rootp, {a_ba}, {a_in}, {a_en}, {{{big}}}, g_);",
          "    top.eval();"]
    for j in range(len(outs)):
        L.append(f"    publish{j}(-1);")
    # everything so far is final: start from a synchronised image
    L += ["    if (twW) sync();", "  }"]
    if gated:
        L.append("  void ngStats(uint64_t& a, uint64_t& b) override { a = top.rootp->__VgRuns; b = top.rootp->__VgIdle; }")
    for j, (ci, ch) in enumerate(outs):
        f = body[body.index(f"  void publish{j}(int64_t c) {{"):]
        puts = [x for x in f[:f.index("\n  }\n")].split("\n") if x.startswith("    put(")]
        L += [f"  void publish{j}(int64_t c) {{", f"    Tm tm_(tpu); uint64_t w[{nw(ch)}] = {{}};"] + puts + [f"    send({j}, c, w);", "  }"]
    for i, (ci, ch) in enumerate(ins):
        f = body[body.index(f"  bool apply{i}(const uint64_t* w) {{"):]
        L += f[:f.index("\n  }\n") + 4].split("\n")
    cons = lambda i, up: (f"if (!consume({i}, z.t{' + 1' if up else ''}, nxt{ins[i][0]}, [&](const uint64_t* w) {{ return apply{i}(w); }})) return wait(prog);")  # noqa: E731
    L += ["  bool wait(bool prog) { if (lwait) return waitL(prog); if (twNet) { netFlush(); needRx = true; } else publishLb(); return prog; }",
          "  bool step() override {", "    Tm tm_(tst); twl = &lg; bool prog = false;", "    for (;;) {",
          "      if (drain()) prog = true;",
          "      if (twRb && twW && an && !inAct && --rbn <= 0) { rbtest(); }",
          "      if (z.t >= T) return finish() || prog;",
          "      const int64_t t = z.t;"]

    def active(P):
        x = extra[P]
        return " || ".join([f"chg{ci}(t)" for _, ci, _ in x["outs"]] + [f"chg{ci}(t)" for ci in x["ck"] + x["latch"]])
    for li, P in enumerate(levels):
        x = extra[P]
        kind, need = kinds[P]
        edge = kind == "ck" or bool(x["latch"]) or any(ins[i][0] in ckin or ins[i][0] in latchin for i in need)
        L += [f"      if (z.ph == {li + 1}) {{", f"        if ({active(P)}) {{",
              f"          if (!inAct) {{ if (blocked()) return wait(prog); begin({1 if edge else 0}); }}"]
        for i in need:
            L.append("          " + cons(i, True))
        L.append("          if (z.pend) { EV(1); z.pend = 0; }")
        for j, ci, ch in x["outs"]:
            L.append(f"          if (chg{ci}(t)) publish{j}(t);")
        L += ["          end();", "        }"]
        L += [f"        z.ph = {li + 2}; prog = true; continue;", "      }"] if li + 1 < len(levels) else \
             ["        z.ph = 0; z.t++; prog = true; continue;", "      }"]
    visit = [f"t % r[{c}] == 0" for c in sorted(ev)] + [f"chg{ci}(t)" for ci, _ in outs] + \
        [f"chg{ci}(t)" for ci in sorted(set(ckin) | set(latchin))] + [f"chg{ci}(t)" for ci, ch in ins if ch["phase"] < Z]
    cond = " || ".join(dict.fromkeys(visit)) or "false"
    L += [f"      if (!({cond}) && !(dump && t % r[0] == 0)) {{ z.t++; continue; }}",
          "      if (!inAct) { if (blocked()) return wait(prog); begin(@RISE@ ? 2 : 1); }"]
    # checkpoints: at the rising edges of the partition's own clocks (or of the primary clock)
    rise = " || ".join(f"(t % r[{c}] == 0 && ((t / r[{c}]) & 1))" for c in sorted({sp.clocks.index(c) for c, _ in clocks} or {0}))
    L[-1] = L[-1].replace("@RISE@", f"({rise})")
    for i, (ci, ch) in enumerate(ins):
        if ch["phase"] >= Z:
            L.append("      " + cons(i, False))
    L += ["      if (dump && t % r[0] == 0 && ((t / r[0]) & 1) && z.rect != t) { if (z.pend) { EV(2); z.pend = 0; } record(); z.npo = po.size(); z.rect = t; }",
          "      bool e = false, d = false, up = false;"]
    for i, (ci, ch) in enumerate(ins):
        if ch["phase"] < Z:
            L.append("      " + cons(i, True))
    for c, pn in clocks:
        cidx = sp.clocks.index(c)
        L.append(f"      if (t % r[{cidx}] == 0) {{ top.{pn_(pn)} = (t / r[{cidx}]) & 1; e = true; up |= (t / r[{cidx}]) & 1; }}")
    inp = []
    for rr in rst:
        inp += ["      if (t % r[0] == 0 && !((t / r[0]) & 1)) {",
                f"        const int rv = ((t / r[0]) >> 1) < rst0 ? {sp.reset[1]} : {1 - sp.reset[1]};",
                f"        if (rv != z.rstv) {{ wr(top.{pn_(rr[1])}, {rr[2]}, 1, (uint64_t)rv); z.rstv = rv; d = true; }}", "      }"]
    bydom = collections.defaultdict(list)
    for rr in pis:
        bydom[sp.dom[rr[4]]].append(rr)
    for dmn, rs in sorted(bydom.items()):
        inp += [f"      if (t % r[{dmn}] == 0 && !((t / r[{dmn}]) & 1)) {{", f"        const uint64_t cyc = (t / r[{dmn}]) >> 1;"]
        for rr in rs:
            b0 = sp.base[rr[4]] + rr[5]
            for lo in range(0, rr[3], 64):
                n = min(64, rr[3] - lo)
                inp.append(f"        wr(top.{pn_(rr[1])}, {rr[2] + lo}, {n}, bits({b0 + lo}, {n}, cyc));")
        inp += ["        d = true;", "      }"]
    skip = getattr(sp, "skipfall", {}).get(p)
    if sp.negedge:
        L += ["      if (e) { if (up) EV(0); else EV(3); z.pend = 0; }"] + inp
    else:
        L += ["      if (up) { EV(0); z.pend = 0; }"] + inp
        if skip:
            L += ["      if (e && !up && !z.pend && !d) {"] + \
                [f"        top.rootp->__Vtrigprevexpr___TOP__{v} = top.{c};" for v, c in skip] + \
                ["        if (prof) evn[3]++;", "      } else if (e && !up) { EV(3); d = false; z.pend = 0; }"]
        else:
            L += ["      if (e && !up) { EV(3); d = false; z.pend = 0; }"]
    L.append("      if (d) z.pend = 1;")
    if plain:
        L.append("      if (z.pend && (" + " || ".join(f"chg{ci}(t)" for _, ci, _ in plain) + ")) { EV(2); z.pend = 0; }")
    for j, ci, ch in plain:
        L.append(f"      if (chg{ci}(t)) publish{j}(t);")
    L.append("      end();")
    if levels:
        L.append("      if (" + " || ".join(active(P) for P in levels) + ") { z.ph = 1; prog = true; continue; }")
    L += ["      z.t++; prog = true;", "    }", "  }"]
    f = body[body.index("  void record() {"):]
    L += f.split("\n")
    # forced rollbacks (TW_RBTEST=n: every n actions to a random uncommitted one) exercise the undo logs
    L += ["  int64_t rbn = 1; uint64_t rbs = 12345, rbhi = 0;",
          "  void rbtest() { rbn = twRb; if (an <= rbhi) return; rbhi = an; rbs = mix64(rbs + me); uint64_t lo = an; while (lo > 0 && an - lo < (uint64_t)twRb && rec[(lo - 1) & (NA - 1)].t >= gvt && lo - 1 >= firstAn()) lo--;",
          "    if (lo < an) { rollback(lo + rbs % (an - lo)); rbcount++; } }",
          "  uint64_t firstAn() { return an > NA / 2 ? an - NA / 2 : 0; } uint64_t rbcount = 0;", "};"]
    return L

MAIN = r"""
int main(int argc, char** argv) {
  argv0 = argv[0];
  cycles = strtoull(argv[1], 0, 10); seed = strtoull(argv[2], 0, 10);
  const char* pof = strcmp(argv[3], "-") ? argv[3] : nullptr; dump = pof != nullptr;
  int nthr = atoi(argv[4]);
  for (int c = 0; c < K; c++) r[c] = argc > 5 + c ? strtoll(argv[5 + c], 0, 10) : 1;
  int64_t rmax = 1; for (int c = 0; c < K; c++) if (r[c] > rmax) rmax = r[c];
  rst0 = 4 * ((rmax + r[0] - 1) / r[0]);
  T = (int64_t)cycles * 2 * r[0]; KP = @K@;
  auto ge = [](const char* n, double d) { const char* e = getenv(n); return e ? atof(e) : d; };
  twStat = (int)ge("TW_STATS", 0); prof = twStat > 0;
  twW = (int64_t)(ge("TW_W", 0) * 2 * r[0]); twConf = (int)ge("TW_CONF", 0); twChk = (int)ge("TW_CHK", 0); twRb = (int)ge("TW_RBTEST", 0);
  twPat = (uint64_t)ge("TW_PAT", 0); twCki = (int64_t)((ge("TW_CKI", 1) - 1) * 2 * r[0] + 1); twPoll = (int64_t)(ge("TW_POLL", std::max(1.0, ge("TW_W", 0) / 8)) * 2 * r[0]);
  twLat = (uint64_t)(ge("TW_LAT_US", 0) * 1000 * twGHz); twGLat = (uint64_t)(ge("TW_GVT_HOPS", 4) * twLat);
  for (int p = 0; p < KP; p++) twMach[p] = p;
  if (twW && strstr(argv[0], "Vtw0")) { fprintf(stderr, "Vtw0 has the plain model, which keeps no undo log\n"); return 3; }
  twDil = ge("TW_DIL", 1); twCap = (uint64_t)ge("TW_CAP", 300000); if (ge("TW_GBPS", 0) > 0) twWire = 8 / ge("TW_GBPS", 0) * twGHz;
  if (const char* e = getenv("TW_MACH")) { int p = 0; for (const char* c = e; *c && p < KP; c++) if (*c >= '0' && *c <= '9') twMach[p++] = *c - '0'; }
  if (twW) { auto p2 = [](uint64_t x) { uint64_t n = 16; while (n < x) n *= 2; return n; }; const uint64_t w = (uint64_t)ge("TW_W", 0) + 4;
    NQ = p2(4 * w); NF = p2(4 * w); NA = p2(12 * w); NS = p2(8 * w); }
  if (getenv("TW_NQ")) NQ = NF = atoi(getenv("TW_NQ"));
  twFrom = (int64_t)(ge("TW_FROM", 0) * 2 * r[0]);
  twNet = (int)ge("TW_NET", 0); twLocal = twW ? (int)ge("TW_LOCAL", 0) : 0; twLw = (uint64_t)(ge("TW_LW_US", 20) * 1000 * twGHz); twLazy = (int)ge("TW_LAZY", 0); twJf = (int)ge("TW_JF", 0); twGap = (uint64_t)(ge("TW_GAP_US", 0) * 1000 * twGHz); twSurp = twW && twNet ? (int)ge("TW_SURP", 1) : 0; twTrust = twW && twNet ? (int)ge("TW_TRUST", 2) : 0; twFlush = (int64_t)(ge("TW_FLUSH", std::max(1.0, ge("TW_W", 0) / 16)) * 2 * r[0]); twRx = twW ? (uint64_t)(ge("TW_RX_US", 10) * 1000 * twGHz) : 0; twInfo = (uint64_t)(ge("TW_INFO_US", 5) * 1000 * twGHz);
  if (twNet) { twGLat = 0; for (int p = 0; p < KP; p++) for (int q = p + 1; q < KP; q++) if (twMach[p] != twMach[q] && !connectPair(p, q)) return 3; }
@FIFOS@
  std::vector<Stepper*> P(@K@, nullptr);
  auto mk = [&](int p) { switch (p) {
@MK@
    } };
  if (nthr < 1) nthr = 1; if (nthr > @K@) nthr = @K@;
  static int tmap[64]; for (int p = 0; p < @K@; p++) tmap[p] = p % nthr;
  if (const char* e = getenv("TW_THR")) for (int p = 0; p < @K@ && e[p]; p++) tmap[p] = e[p] - '0';
  std::atomic<int> ready{0}; std::chrono::steady_clock::time_point t0; uint64_t c0 = 0;
  auto work = [&](int i) {
    int own = -1; for (int p = 0; p < @K@; p++) if (tmap[p] == i) { mk(p); if (own < 0) own = p; }
    ready.fetch_add(1); while (ready.load() < nthr) spin();
    if (i == 0) { t0 = std::chrono::steady_clock::now(); c0 = __rdtsc(); }
    for (;;) {
      bool any = false, all = true; const uint64_t a_ = prof ? __rdtsc() : 0;
      for (int p = 0; p < @K@; p++) if (tmap[p] == i && !P[p]->done) { any |= P[p]->step(); all = false; }
      if (all) break;
      if (!any) { spin(); if (prof) P[own]->idle += __rdtsc() - a_; }
    } };
  std::vector<std::thread> th;
  if (getenv("TW_WATCH")) { static std::vector<Stepper*>* PP = &P; const int sec = atoi(getenv("TW_WATCH")); std::thread([sec] { std::this_thread::sleep_for(std::chrono::seconds(sec)); auto& P = *PP;
@WHERE@
      _exit(9); }).detach(); }
  for (int i = 1; i < nthr; i++) th.emplace_back(work, i);
  work(0);
  for (auto& x : th) x.join();
  double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
  { const uint64_t e_ = __rdtsc(); uint64_t f_ = 0;
@TFROM@
    if (twFrom && f_) printf("{\"from\": %lld, \"steady_sec\": %.6f}\n", (long long)(twFrom / 2 / r[0]), s * double(e_ - f_) / double(e_ - c0)); }
  if (pof) {
    FILE* f = fopen(pof, "w");
    std::vector<size_t> w(@K@);
    for (int p = 0; p < @K@; p++) w[p] = cycles ? P[p]->po.size() / cycles : 0;
    for (uint64_t c = 0; c < cycles; c++) {
      fprintf(f, "%llu ", (unsigned long long)c);
@PO@
      fputc('\n', f); }
    fclose(f); }
  if (twStat) {
@STATS@
  }
  if (getenv("TW_HASH")) {
@HASH@
  }
  printf("{\"cycles\": %llu, \"wall_sec\": %.6f}\n", (unsigned long long)cycles, s);
  fflush(stdout); _exit(0);
}
"""

def poke(sp, p):
    x = os.environ.get("TWGEN_POKE")
    if not x: return ""
    mn = sp.cls[p]; m = re.search(r"VlUnpacked<QData[^;]*?>\s+(" + x + ");", open(os.path.join(sp.dir, f"obj_{mn}", f"V{mn}___024root.h")).read())
    if not m: return ""
    print(f"p{p}: TW_PROG goes to {m[1]}")
    return (f'if (const char* e = getenv("TW_PROG")) {{ FILE* f = fopen(e, "r"); if (!f) {{ perror(e); _exit(3); }} unsigned i; unsigned long long w; while (fscanf(f, "%u %llx", &i, &w) == 2) (*({{ auto* q = &((T{p}*)P[p])->root->{m[1]}[i]; q; }})) = w; '
            f'fclose(f); if (twW) ((T{p}*)P[p])->sync(); }} ')

def gen(sp, sched, rt):
    head = rt[:rt.index("struct S0 final")]
    k = sp.k
    nw = lambda ch: max(1, (ch["bits"] + 63) // 64)  # noqa: E731
    L = [head, '#include "tw_core.h"', "#undef EV", "#define EV(k) do { const uint64_t a_ = prof || twDil > 1 ? __rdtsc() : 0; top.eval(); dil(a_); if (prof) { evc[k] += __rdtsc() - a_; evn[k]++; } } while (0)", f"static Fifo fifo[{max(1, len(sp.chans))}];",
         "template <class R, int A, int B, int C> Fifo& Tw<R, A, B, C>::fifo_(int ci) { return fifo[ci]; }",
         f"static Fifo rxfifo[{max(1, len(sp.chans))}];", "template <class R, int A, int B, int C> Fifo& Tw<R, A, B, C>::rxfifo_(int ci) { return rxfifo[ci]; }"]
    for p in range(k):
        L += stepper(sp, p, sched[p], rt)
    recpos = sp._po_layout()
    po = []
    for item in sp.po:
        if item[0] == "const":
            po.append(f"      fputc('{item[1]}', f);")
        else:
            _, p, pn, i = item
            po.append(f"      fputc(P[{p}]->po[c * w[{p}] + {recpos[(p, pn)] + i}], f);")
    # state hash of the tracked area and the memories, for comparing runs
    hs = []
    for p in range(k):
        mn = sp.cls[p]
        bigs = big_members(open(os.path.join(sp.dir, f"obj_{mn}", f"V{mn}___024root.h")).read())
        hs.append(f"    {{ auto* x = (T{p}*)P[{p}]; uint64_t h = 0, g = 0; const char* L = (const char*)x->root;"
                  f" for (uint32_t o = x->a0; o + 8 <= x->a1; o += 8) h = hmix(h, *(const uint64_t*)(L + o));" +
                  "".join(f" for (size_t o = 0; o + 8 <= sizeof(x->root->{b}); o += 8) g = hmix(g, *(const uint64_t*)((const char*)&x->root->{b} + o));" for b in bigs) +
                  f' printf("{{\\"hash\\": [{p}, \\"%016llx\\", \\"%016llx\\"]}}\\n", (unsigned long long)h, (unsigned long long)g); }}')
    m = MAIN.replace("@K@", str(k)).replace("@PO@", "\n".join(po)) \
        .replace("@FIFOS@", "\n".join(f"  fifo[{ci}].init({nw(ch)}); if (twNet) rxfifo[{ci}].init({nw(ch)});" for ci, ch in enumerate(sp.chans))) \
        .replace("@MK@", "\n".join(f"      case {p}: P[p] = new T{p}; {poke(sp, p)}break;" for p in range(k))) \
        .replace("@STATS@", "\n".join(f"    ((T{p}*)P[{p}])->stats(stderr);" for p in range(k))) \
        .replace("@WHERE@", "\n".join(f"    ((T{p}*)P[{p}])->where(stderr);" for p in range(k))) \
        .replace("@HASH@", "\n".join(hs)) \
        .replace("@TFROM@", "\n".join(f"    f_ = std::max(f_, ((T{p}*)P[{p}])->tfrom);" for p in range(k)))
    return "\n".join(L) + m

if __name__ == "__main__":
    pkl, out = sys.argv[1:3]
    os.makedirs(out, exist_ok=True)
    sp, sched, rt, la = load(pkl)
    if os.environ.get("HDLPDES_FULL_NEED"):            # clocked phases wait for every input below their phase
        sched = {p: sp._schedule(p) for p in range(sp.k)}
        for p in range(sp.k): print(f"p{p}", [(P, k, [[ci for ci, ch in enumerate(sp.chans) if ch["dst"] == p][i] for i in need]) for P, k, need in sched[p]])
    if la:
        print("note: declared lookahead of this split is not used", la.keys())
    open(os.path.join(out, "tw.cpp"), "w").write(gen(sp, sched, rt))
    objs, arch, inc = [], [], []
    for mn in sp.vfiles:
        d = os.path.join(sp.dir, f"obj_{mn}")
        inc += ["-I", d]
        arch += glob.glob(f"{d}/V*__ALL.a")
        if "__VgShadow" in open(f"{d}/V{mn}___024root.h").read():
            objs += hookmodel.hook(d, os.path.join(out, f"hook_{mn}"))
    o = os.path.join(out, "tw.o")
    subprocess.run(["g++", "-std=c++20", "-O2", "-march=native", "-pthread", "-w", "-I", HERE, "-I", INC, "-I", INC + "/vltstd"] + inc + ["-c", os.path.join(out, "tw.cpp"), "-o", o], check=True)
    for exe, hooked in (("Vtw", objs), ("Vtw0", [])):  # Vtw0: the model without undo-log hooks, for runs that wait
        subprocess.run(["g++", "-pthread", o] + hooked + arch + [f"{sp.dir}/vlrt/verilated.o", f"{sp.dir}/vlrt/verilated_threads.o", "-latomic", "-o", os.path.join(out, exe)], check=True)
        print("built", os.path.join(out, exe))
    link = os.path.join(out, "Vsplit")                 # the tool's own runtime on the same models, for comparison
    if os.path.lexists(link): os.remove(link)
    os.symlink(os.path.abspath(os.path.join(sp.dir, "Vsplit")), link)
