"""What the partitions of a split send each other, recorded in a run, and played again to a part of the design.

A design of many dies is cut die by die (tools/autosplit.py): first every die is one partition, and a run records what crosses
(spec key "record", HDLPDES_RECORD=DIR). Then one die is taken apart while the others are played from that recording (spec key
"play"): they send what they sent, at the same times, without being simulated. So the work on a die needs the models of this
die only, however many others there are.

A player waits for nothing. In a run that checks (HDLPDES_SUM=1, or the primary outputs are recorded) it compares everything
that it gets with what its partition got in the recording, and the run compares the primary outputs: the cut of a die is exact
if nothing changes that anybody else can see.

In the end all dies run together, each with the program that was built and checked for it alone (HDLPDES_LINK=DIR): instead of
from the recording, a player gets what it sends from the program of that die, through rings in shared memory, and passes on what
it gets. Nobody has to analyse, compile or hold the whole design for that.

A recorded signal is known by what stays the same however the other dies are cut: the cell in the recorded partition that
drives it, or the cells there that read it. Cells have their names in the flattened design."""
import collections
import hashlib
import itertools
import json
import os
import re
import sys

COPY = re.compile(r"\$rep\d+$")                  # (gsplit.replicate: copies of a cell for other partitions)
READERS = 4                                      # so many of the cells that read a signal are its names


def ends(sp, p):
    """({net: (cell, port, position)} that drives it, {net: [(0: a unit, cell, port, position)] that read it}) in the module of partition p."""
    mods, drv, rd = sp.post["modules"], {}, collections.defaultdict(list)
    for cn, c in mods[sp.mods[p]]["cells"].items():
        unit, nm = c["type"] in mods, COPY.sub("", cn)
        for pn, d in ({pn: q["direction"] for pn, q in mods[c["type"]]["ports"].items()} if unit else c.get("port_directions", {})).items():
            for i, x in enumerate(c["connections"].get(pn, ())):
                if isinstance(x, int):
                    if d == "output":
                        drv[x] = nm, pn, i
                    else:
                        rd[x].append((int(not unit), nm, pn, i))
    return drv, rd


def crossing(sp, arrive=None):
    """What crosses the cuts of an analysed split. Per channel {"src", "dst", "level" and "depth" (its phase in the time step), "nw" words, "runs": [[first bit in
    the message, bits, [cell, port, first bit] that drives them, [[cell, port, first bit] that reads them]]]}; None for the channels of a
    partition to itself and between two that are played. "at": the edges [clock, rises?] at which it can change (clock null: the reset).
    arrive gets {(partition, net in its module): {level: (channel, bit of the message)}}."""
    at, out, pins = {}, [], collections.defaultdict(list)
    for p in range(sp.k):
        for r in sp.pin[p]:
            if r[0] in ("bnd", "early"):
                pins[p, tuple(r[4])].append(r)
    for ci, ch in enumerate(sp.chans):
        a, b = ch["src"], ch["dst"]
        if a == b or a in sp.played and b in sp.played:
            out.append(None)
            continue
        for p in (a, b):
            if p not in at:
                at[p] = ends(sp, p)
        A, B, runs = sp.post["modules"][sp.mods[a]]["ports"], sp.post["modules"][sp.mods[b]]["ports"], []
        drv, rd = at[a][0], at[b][1]
        for pn in sorted(ch["ports"], key=lambda pn: ch["layout"][pn]):
            off, by = ch["layout"][pn][0], collections.defaultdict(list)     # bit of the port -> nets of the receiver
            for r in pins[b, (a, pn)]:
                for i in range(r[3]):
                    by[r[5] + i].append(B[r[1]]["bits"][r[2] + i])
            for i, x in enumerate(A[sp.early.get((a, pn), pn)]["bits"]):
                if i not in by:                  # (in the message, but nobody there reads it)
                    continue
                for y in by[i] if arrive is not None else ():
                    arrive.setdefault((b, y), {}).setdefault(ch["phase"][0], (ci, off + i))
                d, rs = drv.get(x), [list(z[1:]) for z in sorted({z for y in by[i] for z in rd.get(y, ())})[:READERS]]
                k, q = off + i, runs[-1] if runs else None
                if q and q[0] + q[1] == k and ([*d[:2], d[2] - q[1]] if d else None) == q[2] and [[*z[:2], z[2] - q[1]] for z in rs] == q[3]:
                    q[1] += 1
                else:
                    runs.append([k, 1, list(d) if d else None, rs])
        out.append({"src": a, "dst": b, "level": ch["phase"][0], "depth": ch["phase"][1], "nw": max(1, (ch["bits"] + 63) // 64), "runs": runs,
                    "at": [[sp.clocks[c] if c >= 0 else None, int(e)] for c, e in ch["spec"] or ()]})
    return out


def write(sp):
    """Of a split that records: what its channels carry, and who has which primary outputs, for those that play it."""
    f, po = os.path.join(sp.dir, "crossing.json"), [[p, len(list(g))] for p, g in itertools.groupby(-1 if x[0] == "const" else x[1] for x in sp.po)]
    text = json.dumps({"parts": {str(q): p for q, p in sp.unit_of.items()}, "units": sorted(sp.units), "dup": sorted(sp.duplicated), "po": po,
                       "channels": crossing(sp)}, separators=(",", ":"))
    if not os.path.exists(f) or open(f).read() != text:
        open(f, "w").write(text)


class Recording:
    """Where the signals are in the recordings of a split (d: its build directory). me: the recorded partition that is simulated now; what goes to
    several partitions is in several channels, and this one takes it from its own."""

    def __init__(self, d, me=None):
        text = open(os.path.join(d, "crossing.json")).read()
        x = json.loads(text)
        self.dir, self.key, self.chans = os.path.abspath(d), key(text), x["channels"]
        self.parts = {int(q): p for q, p in x["parts"].items()}              # partition of its spec -> of the recordings
        self.units, self.dup = set(x["units"]), set(x["dup"])                # (dup: clock makers, of which every die that uses them has a copy)
        self.po = [p for p, n in x["po"] for _ in range(n)]                  # partition that puts out each bit of the primary outputs (-1: a constant)
        # (partition, cell, port, bit) that drives a signal -> {level of the time step: (channel, bit of its message)}
        self.sent = collections.defaultdict(dict)
        for ci, ch in sorted(enumerate(self.chans), key=lambda x: bool(x[1]) and x[1]["dst"] != me):
            for off, n, d_, _ in ch["runs"] if ch else ():
                for i in range(n) if d_ else ():
                    self.sent[ch["src"], d_[0], d_[1], d_[2] + i].setdefault(ch["level"], (ci, off + i))

    def inside(self, cell):
        """Was the cell of a flattened design (its path, with a dot before its name) in one of the units of the recorded split?"""
        while "." in cell:
            cell = cell.rpartition(".")[0]
            if cell in self.units:
                return True
        return False

    def pieces(self, ch, p):
        """Where channel ch of a split (an entry of crossing()), which partition p of the recordings sends because it is played, is in the recordings:
        [[channel there, its first bit there, first bit in the message, bits, name]], [names of the bits that are not there]."""
        out, lost = [], []
        for off, n, d, _ in ch["runs"]:
            new = True
            for i in range(n):
                v = of_level(d and self.sent.get((p, d[0], d[1], d[2] + i)), ch["level"])
                name = f"{d[0]}.{d[1]}[{d[2] + i}]" if d else "?"
                if not v:
                    lost.append(name)
                    new = True
                elif new or not more(out, *v, off + i):
                    out.append([*v, off + i, 1, name])
                    new = False
        return out, lost


def differ(d, a, b):
    """The channels in which two recordings a and b of the same split (d: its build directory) are not the same, as far as anybody reads them."""
    import numpy as np
    out = [x for x in ("run", "po") if open(os.path.join(a, x), "rb").read() != open(os.path.join(b, x), "rb").read()]
    for ci, ch in enumerate(Recording(d).chans):
        if ch:
            read = np.zeros(64 * ch["nw"], np.uint8)
            for off, n, _, _ in ch["runs"]:
                read[off:off + n] = 1
            seq = []
            for x in a, b:
                m = np.fromfile(os.path.join(x, str(ci)), np.uint64).reshape(-1, 1 + ch["nw"])
                m[:, 1:] &= np.packbits(read, bitorder="little").view(np.uint64)
                seq.append(m[np.concatenate([[True], (m[1:, 1:] != m[:-1, 1:]).any(1)])])
            if not np.array_equal(*seq):
                out.append(str(ci))
    return out


def of_level(at, level):
    "From {level of a time step: what carries a signal then}. (It can have several values in a time step, one after the clocks of each level.)"
    return at and (at.get(level) or (next(iter(at.values())) if len(at) == 1 else None))


def more(out, ci, there, here):
    "Is bit `there` of channel ci for bit `here` the next one of the last piece? Then it is in it now."
    q = out[-1] if out else None
    if not q or q[0] != ci or q[1] + q[3] != there or q[2] + q[3] != here or q[3] == 64:
        return False
    q[3] += 1
    return True


def key(text):
    return hashlib.sha1(text.encode()).hexdigest()[:16]


# ------------------------------------------------------------------------------ the runtime's part of it
OUTPUTS = r"""
// A checksum of every primary output for every POB cycles: a recording keeps them, a run that plays one compares its own with them
static constexpr uint64_t POB = 1000;
static std::vector<uint64_t> poSums(const std::vector<const std::string*>& po) {
  const uint64_t nb = (cycles + POB - 1) / POB, n = std::size(POT); std::vector<uint64_t> h(n * nb);
  for (uint64_t i = 0; i < n; i++) if (POT[i][0] != -1 && cycles) { const bool k = POT[i][0] < 0; const std::string& s = *po[k ? 0 : POT[i][0]]; const size_t w = s.size() / cycles;
      for (uint64_t c = 0; c < cycles; c++) { uint64_t& x = h[i * nb + c / POB]; x = (x ^ (uint64_t)(k ? POT[i][1] : s[c * w + POT[i][1]])) * 1099511628211ull + 1; } }
  return h; }
static std::string poName(int i) { for (const auto& x : PON) { if (i < x.w) return x.w > 1 ? std::string(x.n) + "[" + std::to_string(i) + "]" : x.n; i -= x.w; } return "?"; }
"""

RECORDER = r"""
// HDLPDES_RECORD=DIR: what goes from die to die in this run is written to DIR, one file per channel: {time, words} of every message with other
// values than the one before. DIR/po has the checksums of the primary outputs; DIR/run, written last, says which run it was. If every die has a
// program of its own and they run connected, each writes what its die sends, and po.N and run.N for die N (see autosplit.py, dies --apart)
static std::vector<FILE*> recf; static std::vector<std::vector<uint64_t>> recl;
static void rec(int ci, const uint64_t* s, int nw) { auto& l = recl[ci]; if (!l.empty() && !memcmp(l.data(), s + 3, 8 * nw)) return;
  l.assign(s + 3, s + 3 + nw); fwrite(s, 8, 1, recf[ci]); fwrite(s + 3, 8, nw, recf[ci]); }
static FILE* recFile(const char* d, const std::string& x) { const std::string y = std::string(d) + "/" + x; FILE* f = fopen(y.c_str(), "wb"); if (!f) { perror(y.c_str()); exit(2); } return f; }
static void recOpen(const char* d, const std::vector<int>& cis, size_t n) {
  mkdir(d, 0777); remove((std::string(d) + "/run" + RECPART).c_str()); recf.assign(n, nullptr); recl.resize(n);
  for (int ci : cis) { recf[ci] = recFile(d, std::to_string(ci)); setvbuf(recf[ci], nullptr, _IOFBF, 1 << 18); } }
static void recClose(const char* d, const std::vector<const std::string*>& po) {
  const std::vector<uint64_t> h = poSums(po); FILE* f = recFile(d, std::string("po") + RECPART); fwrite(h.data(), 8, h.size(), f); recf.push_back(f);
  for (FILE* f : recf) if (f && fclose(f)) { perror(d); exit(2); }
  f = recFile(d, std::string("run") + RECPART); fprintf(f, "%s %llu %llu", RECKEY, (unsigned long long)cycles, (unsigned long long)seed);
  for (int c = 0; c < K; c++) fprintf(f, " %lld", (long long)r[c]);
  fputc('\n', f); if (fclose(f)) { perror(d); exit(2); } }
"""

PLAYER = r"""
// A partition that is not simulated: what it sends comes from the recording of another split (HDLPDES_PLAY=DIR, see tools/boundary.py), at once.
// In a run that checks, it compares what it gets with what the recorded partition got
struct Tape { const uint64_t* b = nullptr; size_t n = 0, st = 0; };      // the messages of a recorded channel: {time, words}
static std::vector<Tape> tapes; static bool check = false, live = false; static uint64_t played = 0;   // (cycles in the recording)
static int64_t nxtc(int ci, int64_t t);
static void playOpen(const std::string& d, const std::vector<std::array<int, 2>>& cs) {
  char k[64] = ""; unsigned long long cy = 0, se = 0; bool same = false;
  if (FILE* f = fopen((d + "/run").c_str(), "r")) { same = fscanf(f, "%60s %llu %llu", k, &cy, &se) == 3 && !strcmp(k, RECKEY);
    for (int c = 0; c < K; c++) { long long x; same = same && fscanf(f, "%lld", &x) == 1 && x == r[c]; } fclose(f); }
  if (!same || se != seed || cy < cycles) {
    fprintf(stderr, "%s: no recording of %llu cycles of that split with this seed and these clock ratios\n", d.c_str(), (unsigned long long)cycles); exit(2); }
  played = cy;
  for (auto [ci, nw] : cs) { if (ci >= (int)tapes.size()) tapes.resize(ci + 1);
    Tape& t = tapes[ci]; t.st = 1 + nw; const int fd = open((d + "/" + std::to_string(ci)).c_str(), O_RDONLY); struct stat s;
    if (fd < 0 || fstat(fd, &s) || !s.st_size || s.st_size % (8 * t.st)) { fprintf(stderr, "%s/%d: not a recorded channel\n", d.c_str(), ci); exit(2); }
    t.n = s.st_size / (8 * t.st); void* m = mmap(nullptr, s.st_size, PROT_READ, MAP_SHARED, fd, 0); close(fd);
    if (m == MAP_FAILED) { perror(d.c_str()); exit(2); } madvise(m, s.st_size, MADV_SEQUENTIAL); t.b = (const uint64_t*)m; } }
// HDLPDES_LINK=DIR: the other dies are not played but simulated at the same time, by programs of their own, and a recording is only needed for a run
// that checks. A recorded channel between two of them has a ring for each channel here that brings a part of it, DIR/<recorded channel>.<part>: its
// part of the message for every time at which the recorded channel can change, {number + 1 | time, next time, changed, words}, as in Chan. The sender
// makes them. (Another computer: tools/relay.cpp keeps the rings of two directories the same)
struct Ring : Wire { int of, from; };                                    // (the recorded channel; the channel here that brings it, -1: it comes from there)
static std::vector<Ring> rings;
static Wire::Run thisRun() { Wire::Run x{}; snprintf(x.key, sizeof x.key, "%s", RECKEY); x.cycles = cycles; x.seed = seed; x.nr = std::max<uint64_t>(NR, 16);
  double most = 0, rate = 0; for (int c = 0; c < K; c++) { most = std::max(most, 2.0 * r[c]); rate += 1.0 / r[c]; if (c < 32) x.ratio[c] = r[c]; }
  while (x.nr < 2 * most * rate + 8 && x.nr < 65536) x.nr *= 2;          // (what comes between two edges of the slowest clock, twice)
  return x; }
static void ringMake(const std::string& d, int of, int from, int part, int parts, const std::vector<Wire::Piece>& ps) { Ring w; w.of = of; w.from = from;
  Wire::Run x = thisRun(); x.parts = parts; x.nb = ps.size(); for (const auto& p : ps) if (p.here != Wire::CONST) x.nw = std::max(x.nw, (p.here + p.n + 63) / 64);
  w.make(d + "/" + std::to_string(of) + "." + std::to_string(part), x, ps.data()); rings.push_back(w); }
// needs: {first bit, bits} of what this program reads. (If nothing of that is in a ring, its sender waits for nobody)
static void ringOpen(const std::string& d, int of, const std::vector<std::array<uint64_t, 2>>& needs) { const Wire::Run x = thisRun(); uint64_t parts = 1;
  for (uint64_t k = 0; k < parts; k++) { Ring w; w.of = of; w.from = -1;
    w.open(d + "/" + std::to_string(of) + "." + std::to_string(k), getenv("HDLPDES_STALL") ? atof(getenv("HDLPDES_STALL")) : 60);
    if (memcmp(&x, &w.h->run, offsetof(Wire::Run, parts))) {
      fprintf(stderr, "%s: that die was built for another split into dies, or runs for other cycles, with another seed or other clock ratios\n", w.name.c_str()); exit(2); }
    bool any = false; for (auto [bit, n] : needs) for (auto* p = w.at(bit); p < w.end() && p->there < bit + n; p++) any |= p->here != Wire::CONST;
    if (!any) w.h->cons.store(Wire::NOBODY, std::memory_order_release);
    parts = w.h->run.parts; rings.push_back(w); } }
// The values before the first clock edge depend on each other across the dies, as they do across partitions (startValues). So the first START messages of
// every ring are rounds in which each die says what it starts with, as far as it knows what the others start with
static std::vector<std::vector<uint64_t>> starts;                        // by ring
// what this die puts out as constants in recorded channels: {channel, first bit, bits, value, name}
struct Fixed { int w, bit, n; uint64_t v; const char* name; };
static std::vector<Fixed> fixeds;
struct Player : Stepper {
  struct Src { const uint64_t *b, *e; size_t st; int feed; };            // in a recorded channel: the last message that counts, the end
  struct Line { int ci, nw, from, at; bool all; std::vector<Src> s; std::vector<std::array<int, 5>> ps;
    int64_t c = -1; uint64_t i = 0, cc = 0; std::vector<uint64_t> w, x; std::vector<int> to; bool any = false;
    bool upTo(int64_t t) { bool any = false; for (Src& a : s) while (a.b + a.st < a.e && (int64_t)a.b[a.st] <= t) { a.b += a.st; any = true; } return any; }
    void value(std::vector<uint64_t>& v, bool early = true) const { for (const auto& p : ps) if (early || !p[4]) put(v.data(), p[2], p[3], get(s[p[0]].b + 1, p[1], p[3])); } };
  // HDLPDES_LINK. A ring from there, as far as one line from there has read it ({time, words}: what it said last), and what goes there, put together from
  // what comes in here {line, its bit, bit there, bits}: a part of recorded channel `of`, for ring w, or if this run records, all of it (w = -1)
  struct Feed { int w; uint64_t i = START; int64_t h = -2; std::vector<uint64_t> v; };
  struct Post { int w, of, nw; std::vector<std::array<int, 4>> ps{}; std::vector<int> ls{}; int64_t c = -1; uint64_t i = START, cc = 0;
    std::vector<uint64_t> x = std::vector<uint64_t>(nw + 1), y = x, s = std::vector<uint64_t>(nw + 3); };
  std::vector<Feed> feeds; std::vector<Post> posts; std::map<int, std::vector<int>> fw; mutable int64_t early = 0;
  std::vector<Line> out, in; const char* const* names = nullptr; unsigned calls = 0; std::atomic<bool> held{false}, more{false};   // (see serve)
  uint64_t nbad = 0; int64_t tbad = INT64_MAX; std::string bad;           // messages that differ from the recording, the first one
  // v: for every channel {sends?, number, words, shares words with others?, sender, recorded channels, their numbers.., pieces, {which of them, bit there,
  // bit here, bits, comes once more in the same time step?}..}, then -1; the recorded channels to there from the die that is simulated, then -1. nm: the names of the pieces that come in
  void lines(const int* v, const char* const* nm) { names = nm; int at = 0;
    while (*v >= 0) { Line l; const bool o = *v++; l.ci = *v++; l.nw = *v++; l.all = *v++; l.from = *v++; l.at = at; l.w.assign(l.nw + 1, 0); l.x = l.w;
      const int* cs = v + 1;
      for (int n = *v++; n--; v++) { if (*v >= (int)tapes.size()) tapes.resize(*v + 1);
        const Tape& t = tapes[*v]; l.s.push_back({t.b, t.b + t.n * t.st, t.st, -1}); }
      for (int n = *v++; n--; v += 5) { l.ps.push_back({v[0], v[1], v[2], v[3], v[4]}); at += !o; if (live && !o && !recf.empty()) whole(cs[v[0]], l, v); }
      if (live) { if (o) feed(l, cs); else post(l); }
      (o ? out : in).push_back(l); }
    if (live && !recf.empty()) for (v++; *v >= 0; v++) whole(*v);          // (all that the recorded partition got from here, if only constants)
    for (Line& l : out) { for (Src& a : l.s) if (live) a.b = feeds[a.feed].v.data();
      l.value(l.w); send(l, true); } }
  // what this line sends comes from rings: of recorded channels cs[..], those with its bits, and the constants in them
  void feed(Line& l, const int* cs) { std::vector<std::array<int, 5>> ps; l.s.clear(); starts.resize(rings.size());
    for (int w = 0; w < (int)rings.size(); w++) { const Ring& R = rings[w]; const size_t n = ps.size(); if (R.from >= 0) continue;
      for (const auto& p : l.ps) if (const uint64_t lo = p[1], hi = lo + p[3]; cs[p[0]] == R.of) for (auto* q = R.at(lo); q < R.end() && q->there < hi; q++) {
            const uint64_t a = std::max(lo, q->there), b = std::min(hi, q->there + q->n); const int to = p[2] + (a - lo), at = a - q->there, n = b - a;
            if (q->here == Wire::CONST) put(l.w.data(), to, n, q->from >> at); else ps.push_back({(int)l.s.size(), (int)q->here + at, to, n, 0}); }
      if (ps.size() == n) continue;
      starts[w].resize(R.nw); fw[w].push_back(feeds.size()); l.s.push_back({nullptr, nullptr, 0, (int)feeds.size()});
      feeds.push_back({w}); feeds.back().v = starts[w]; feeds.back().v.insert(feeds.back().v.begin(), (uint64_t)-1); }
    l.ps = ps; }
  // what comes in on this line goes into the rings of its own ...
  void post(Line& l) { const int me = in.size();
    for (int w = 0; w < (int)rings.size(); w++) if (const Ring& R = rings[w]; R.from == l.ci) { l.to.push_back(posts.size()); posts.push_back({w, R.of, R.nw});
        posts.back().ls = {me}; for (const auto& p : R) if (p.here != Wire::CONST) posts.back().ps.push_back({me, (int)p.from, (int)p.here, (int)p.n}); } }
  // ... and into the recording, with what comes in on the others
  int whole(int of) { for (size_t o = 0; o < posts.size(); o++) if (posts[o].w < 0 && posts[o].of == of) return o;
    posts.push_back({-1, of, NWW[of]}); for (const Fixed& k : fixeds) if (k.w == of) put(posts.back().x.data(), k.bit, k.n, k.v);
    return posts.size() - 1; }
  void whole(int of, Line& l, const int* v) { const int o = whole(of), me = in.size(); Post& q = posts[o]; q.ps.push_back({me, v[2], v[1], v[3]});
    if (q.ls.empty() || q.ls.back() != me) { q.ls.push_back(me); l.to.push_back(o); } }
  // round n of the start: to the others, what this die starts with, as far as it is known (Chan::first); from them, has anything changed?
  void startSend(int n) { for (Post& o : posts) { if (o.w < 0) continue;
      for (const auto& p : o.ps) put(o.x.data(), p[2], p[3], get(chan[in[p[0]].ci].first.data(), p[1], p[3]));
      Wire& w = rings[o.w]; while (!w.room(n, o.cc)) usleep(10);
      uint64_t* s = w.slot(n); s[0] = s[1] = (uint64_t)-1; s[2] = 1; memcpy(s + 3, o.x.data(), 8 * o.nw); w.pub(n); } }
  bool startGet(int n) { bool any = false;
    for (const auto& [k, fs] : fw) { Wire& w = rings[k]; for (uint64_t i = 0; !w.has(n); i++) if (i > 1000) usleep(10);
      if (memcmp(starts[k].data(), w.slot(n) + 3, 8 * w.nw)) { memcpy(starts[k].data(), w.slot(n) + 3, 8 * w.nw); any = true; }
      w.h->cons.store(n + 1, std::memory_order_release); }
    return any; }
  // all that this line needs for its message of time t has come (or, if it has sent its last one, all that there is)
  bool come(Line& l, int64_t t) { bool all = true;
    for (Src& a : l.s) { Feed& f = feeds[a.feed]; Wire& w = rings[f.w];
      while (f.h <= t) { if (!w.has(f.i)) { all = false; break; }
        const uint64_t* s = w.slot(f.i);
        if (s[2]) { if (f.i > START) l.any = true;
          else if (memcmp(f.v.data() + 1, s + 3, 8 * w.nw)) { fprintf(stderr, "%s: the values before the first clock edge do not settle\n", w.name.c_str()); _exit(4); }
          memcpy(f.v.data() + 1, s + 3, 8 * w.nw); }
        f.h = (int64_t)s[1]; if (!(++f.i & (w.nr / 8 - 1))) { uint64_t n = UINT64_MAX; for (int x : fw[f.w]) n = std::min(n, feeds[x].i); w.h->cons.store(n, std::memory_order_release); } } }
    return all; }
  bool talk() { bool any = false, all = true;
    if (!early) { early = 1; for (Ring& w : rings) if (w.from >= 0) __atomic_store_n(&w.h->ready, 1, __ATOMIC_RELEASE); }   // (this program has built its models)
    for (Line& l : out) { const uint64_t nr = chan[l.ci].nr;
      while (l.c < T) { if (l.i - l.cc >= nr && l.i - (l.cc = chan[l.ci].cons.load(std::memory_order_acquire)) >= nr) break;
        if (!come(l, l.c)) break;
        bool d = l.all; if (l.any) { l.x = l.w; l.value(l.w); d |= l.x != l.w; l.any = false; }
        send(l, d); any = true; }
      all &= l.c >= T && come(l, T - 1); }
    for (Line& l : in) { Chan& C = chan[l.ci];
      // (the next message is one of time l.c: not before all that is put together from this line has gone out for the times before)
      for (;;) { int64_t lim = INT64_MAX; for (int o : l.to) lim = std::min(lim, posts[o].c);
        if (l.c > lim || !C.has(l.i)) break;
        const uint64_t* s = C.slot(l.i); if (check) compare(l, s); else if (s[2] || l.all || l.nw <= 4) memcpy(l.w.data(), s + 3, 8 * l.nw);
        l.c = (int64_t)s[1]; __atomic_store_n(&l.i, l.i + 1, __ATOMIC_RELAXED); C.cons.store(l.i, std::memory_order_release); any = true; }
      all &= l.i && l.c >= T; }
    for (Post& o : posts) { Ring* w = o.w < 0 ? nullptr : &rings[o.w];
      while (o.c < T) { bool ok = true; for (int i : o.ls) ok &= in[i].i && in[i].c > o.c;
        if (!ok || (w && !w->room(o.i, o.cc))) break;
        for (const auto& p : o.ps) put(o.x.data(), p[2], p[3], get(in[p[0]].w.data(), p[1], p[3]));
        uint64_t* s = w ? w->slot(o.i) : o.s.data(); const bool d = o.c < 0 || o.x != o.y; const int64_t n = nxtw(o.of, o.c);
        s[0] = (uint64_t)o.c; s[1] = (uint64_t)n; s[2] = d; if (d) { memcpy(s + 3, o.x.data(), 8 * o.nw); o.y = o.x; }
        if (w) w->pub(o.i); else if (d) rec(o.of, s, o.nw);
        o.c = n; __atomic_store_n(&o.i, o.i + 1, __ATOMIC_RELAXED); any = true; }
      all &= o.c >= T; }
    __atomic_store_n(&done, all, __ATOMIC_RELAXED); return any; }
  void send(Line& l, bool d) { Chan& C = chan[l.ci]; uint64_t* s = C.slot(l.i);
    s[0] = (uint64_t)l.c; s[1] = (uint64_t)nxtc(l.ci, l.c); s[2] = d; if (d || l.nw <= 4) memcpy(s + 3, l.w.data(), 8 * l.nw);
    l.c = (int64_t)s[1]; C.pub(l.i); __atomic_store_n(&l.i, l.i + 1, __ATOMIC_RELAXED); }
  bool step() override { if (++calls & 7) return false;                                        // (the partitions that this thread simulates have the time)
    bool any = false, all = true;
    for (Line& l : out) { const uint64_t nr = chan[l.ci].nr;
      if (l.c < T && l.i - l.cc >= nr / 2) l.cc = chan[l.ci].cons.load(std::memory_order_acquire);
      if (l.i - l.cc < nr / 2) for (; l.c < T && l.i - l.cc < nr; any = true) { bool d = l.all;
          if (l.upTo(l.c)) { l.x = l.w; l.value(l.w); d |= l.x != l.w; }
          send(l, d); }
      all &= l.c >= T; }
    for (Line& l : in) { Chan& C = chan[l.ci]; const uint64_t pp = C.prod.load(std::memory_order_acquire);
      if (pp > l.i) { any = true; if (check) for (uint64_t i = l.i; i < pp; i++) compare(l, C.slot(i));
        l.c = (int64_t)C.slot(pp - 1)[1]; __atomic_store_n(&l.i, pp, __ATOMIC_RELAXED); C.cons.store(pp, std::memory_order_release); }
      all &= l.i && l.c >= T; }
    done = all; return any; }
  // (What is there before the start, until the reset comes at time 0, does not count: a clock that is high then has an edge, or none, as Verilator
  // happened to simplify the logic in front of it, and registers have other values until they are reset. At time 0 the last value in the time step
  // counts: what is sent before that, for clocks of lower levels, does not have the reset of other partitions yet, and there are no such clocks then)
  void compare(Line& l, const uint64_t* s) { const int64_t t = (int64_t)s[0]; l.upTo(t);
    if (s[2] || l.all || l.nw <= 4) memcpy(l.w.data(), s + 3, 8 * l.nw);
    if (t < 0 && !s[1]) return;
    l.x = l.w; l.value(l.x, t != 0); if (l.x == l.w) return;
    nbad++; if (t >= tbad) return;
    for (size_t i = 0; i < l.ps.size(); i++) { const auto& p = l.ps[i]; const uint64_t a = get(l.w.data(), p[2], p[3]), b = get(l.x.data(), p[2], p[3]);
      if (a != b) { char z[400]; bad = (snprintf(z, sizeof z, "%s and up (%d bits) got %llx from partition %d, and %llx in the recording", names[l.at + i], p[3],
          (unsigned long long)a, l.from, (unsigned long long)b), z); tbad = t; return; } } }
  // (a die whose program is not ready yet: time goes on)
  int64_t at() const override { int64_t n = 0; for (auto* v : {&out, &in}) for (const Line& l : *v) n += __atomic_load_n(&l.i, __ATOMIC_RELAXED);
    for (const Feed& f : feeds) if (!__atomic_load_n(&rings[f.w].h->ready, __ATOMIC_RELAXED)) return n + ++early;
    for (const Post& o : posts) n += __atomic_load_n(&o.i, __ATOMIC_RELAXED);
    return n; }
  void stuck(int p) const override { if (!live) { fprintf(stderr, "  partition %d is played and waits for nothing\n", p); return; }
    for (const Line& l : out) if (l.c < T) for (const Src& a : l.s) if (const Feed& f = feeds[a.feed]; f.h <= l.c) {
          fprintf(stderr, "  partition %d is simulated elsewhere: nothing from there in %s after time %lld\n", p, rings[f.w].name.c_str(), (long long)f.h); return; }
    fprintf(stderr, "  partition %d is simulated elsewhere, and has sent all that it can\n", p); }
#ifdef HDLPDES_STATE
  void state(FILE*) override {}
#endif
};
// In a connected run, the players belong to no thread. Every thread looks after them between its evals, one at a time, so that what comes from other dies
// does not wait for the end of an eval as long as any thread is idle; and when it has just sent something to them, before its next eval (must: a thread
// that is at it already goes through them once more)
static std::vector<Player*> linked;
static bool serve(bool& all, bool must = false) { bool any = false;
  for (Player* q : linked) { if (__atomic_load_n(&q->done, __ATOMIC_RELAXED)) continue;
    all = false; if (must) q->more.store(true);
    while (!q->held.load() && !q->held.exchange(true)) {
      q->more.store(false); any |= q->talk(); q->held.store(false); if (!q->more.load()) break; } }
  return any; }
// Was everything as in the recording?
static bool playSame(const std::string& d, const std::vector<Stepper*>& P, const std::vector<const std::string*>& po) {
  bool ok = true;
  for (size_t p = 0; p < P.size(); p++) if (auto* q = dynamic_cast<Player*>(P[p]); q && q->nbad) { ok = false;
      fprintf(stderr, "partition %zu, which is played, got %llu message(s) that differ from the recording, first at time %lld (cycle %lld): %s\n", p,
        (unsigned long long)q->nbad, (long long)q->tbad, (long long)(q->tbad / (2 * r[0])), q->bad.c_str()); }
  for (Fixed& k : fixeds) { const Tape& t = tapes[k.w];
    for (size_t i = t.n > 1 && !t.b[t.st]; i < t.n && (int64_t)t.b[i * t.st] < T; i++) if (const uint64_t x = get(t.b + i * t.st + 1, k.bit, k.n); x != k.v) { ok = false;
        fprintf(stderr, "%s and up (%d bits) is constant here, %llx, and %llx in the recording at time %lld\n", k.name, k.n, (unsigned long long)k.v,
          (unsigned long long)x, (long long)t.b[i * t.st]); break; } }
  if (!dump) return ok;
  const std::vector<uint64_t> h = poSums(po); const uint64_t nb = (cycles + POB - 1) / POB, full = cycles == played ? nb : cycles / POB, nr = (played + POB - 1) / POB, n = std::size(POT);
  std::vector<uint64_t> q(n * nr); FILE* f = fopen((d + "/po").c_str(), "rb");
  if (!f || fread(q.data(), 8, q.size(), f) != q.size()) { fprintf(stderr, "%s/po: not the primary outputs of a recording\n", d.c_str()); return false; }
  fclose(f); uint64_t nbad = 0, b0 = UINT64_MAX; int first = 0;
  for (uint64_t i = 0; i < n; i++) if (POT[i][0] != -1) for (uint64_t b = 0; b < full; b++) if (h[i * nb + b] != q[i * nr + b]) { nbad++; if (b < b0) { b0 = b; first = i; } break; }
  if (nbad) fprintf(stderr, "%llu primary output bit(s) differ from the recording, the first one within cycles %llu to %llu: %s\n", (unsigned long long)nbad,
      (unsigned long long)(b0 * POB), (unsigned long long)((b0 + 1) * POB), poName(first).c_str());
  return ok && !nbad; }
"""


def simulated(sp, rec):
    "The recorded partition that split sp takes apart."
    return next(p for p in range(1 + max(rec.parts.values())) if p not in sp.played.values())


def link(sp, rec, X, arrive):
    """C++: the next time after t at which a recorded channel can change, for those that the dies send each other. And for those who let the programs
    of several dies run together (sp.links): {"die": the partition of the recorded split that is simulated here, "key", "needs" and "gives":
    {channel: [[first bit, bits]]} that the program gets from the others, and that it has for them, "fixed": [[channel, first bit, bits, value, name]]
    of what it has for them because it is constant (0 if nothing drives it, as in Verilator), "lost": {channel: names} of what they would miss,
    "po": [[first bit, bits]] of the primary outputs that it puts out, "pos": bits of all primary outputs}.
    sp.taken: {channel of this split to a partition that is played: pieces as from Recording.pieces, for everything that the recorded one got}."""
    me, lost = simulated(sp, rec), collections.defaultdict(list)
    io, mods = {"needs": {}, "gives": {}}, sp.post["modules"]
    for ci, ch in enumerate(rec.chans):
        if ch and me in (ch["src"], ch["dst"]):
            io["gives" if ch["src"] == me else "needs"][ci] = set()
    for ch in X:
        if ch and ch["src"] in sp.played:
            for ci, off, _, n, name in rec.pieces(ch, sp.played[ch["src"]])[0]:
                if ci in io["needs"]:
                    io["needs"][ci].update(range(off, off + n))
                else:                            # (the recording has it, but not between these two)
                    lost[ci].append(name)
    # what the others got in the recording: the message that brings it to the cells that read it, or the constant there. (Several bits
    # of a die's outputs can be one signal inside of it, and it is sent once.)
    fixed, sp.taken = [], collections.defaultdict(list)
    for p, rp in sp.played.items():
        cells = {COPY.sub("", cn): c["connections"] for cn, c in mods[sp.mods[p]]["cells"].items()}
        for ci in (ci for ci in io["gives"] if rec.chans[ci]["dst"] == rp):
            for off, n, _, rs in rec.chans[ci]["runs"]:
                for i in range(n):
                    x, name = next(((v[0], f"{c}.{pn}[{k + i}]") for c, pn, k in rs for v in [cells.get(c, {}).get(pn, ())[k + i:k + i + 1]] if v),
                                   (None, f"{rs[0][0]}.{rs[0][1]}[{rs[0][2] + i}]" if rs else "?"))
                    at = arrive.get((p, x), {})
                    v = of_level(at, rec.chans[ci]["level"])
                    if v:
                        early = int(any(w != v and lv > next(z for z, y in at.items() if y == v) for lv, w in at.items()))
                        if sp.taken[v[0]] and sp.taken[v[0]][-1][5] != early or not more(sp.taken[v[0]], ci, off + i, v[1]):
                            sp.taken[v[0]].append([ci, off + i, v[1], 1, name, early])
                    elif isinstance(x, str):
                        v, q = int(x == "1"), fixed[-1] if fixed else None
                        if q and q[0] == ci and q[1] + q[2] == off + i and q[2] < 64:
                            q[2], q[3] = q[2] + 1, q[3] | v << q[2]
                        else:
                            fixed.append([ci, off + i, 1, v, name])
                    else:
                        lost[ci].append(name)
                        continue
                    io["gives"][ci].add(off + i)

    def runs(v):
        out = []
        for i in sorted(v):
            if out and sum(out[-1]) == i:
                out[-1][1] += 1
            else:
                out.append([i, 1])
        return out
    sp.links = {"die": me, "key": rec.key, **{k: {ci: runs(v) for ci, v in sorted(x.items())} for k, x in io.items()}, "fixed": fixed, "lost": lost,
                "po": runs(i for i, x in enumerate(sp.po) if x[0] == "const" or x[1] not in sp.played), "pos": len(sp.po)}
    L = ["static int64_t nxtw(int w, int64_t t) { int64_t n = INT64_MAX;", "  switch (w) {"]
    for ci in sorted({*io["needs"], *io["gives"]}):
        ev = ["nextRst(t)" if c is None else f"nextEdge(t, {sp.clocks.index(c)}, {e})" for c, e in rec.chans[ci]["at"]]
        L.append(f"    case {ci}: " + " ".join(f"n = std::min<int64_t>(n, {x});" for x in ev) + " break;")
    return L + ["  } return n; }", f"static const int NWW[] = {{{', '.join(str(ch['nw'] if ch else 0) for ch in rec.chans)}}};   // words of the recorded channels"]


def table(sp, rec, X):
    """For the runtime of a split: {played partition: ([numbers], [names]) for Player::lines}, [(channel of the recordings that it needs, words)], [names of the
    bits that it gets from players but the recordings do not have], (bits that the players cannot compare, all that they get)."""
    out, used, lost, no, n = {}, {*sp.links["needs"], *sp.links["gives"]}, [], 0, 0
    for p, rp in sp.played.items():
        v, names = [], []
        for ci, ch in enumerate(X):
            if ch is None or p not in (ch["src"], ch["dst"]):
                continue
            sends = ch["src"] == p
            if sends:
                ps, miss = rec.pieces(ch, rp)
                lost += miss
            else:
                ps = sp.taken.get(ci, [])
                all_ = {i for r in ch["runs"] for i in range(r[0], r[0] + r[1])}
                no, n = no + len(all_ - {i for q in ps for i in range(q[2], q[2] + q[3])}), n + len(all_)
                names += [q[4] for q in ps]
            cs = sorted({q[0] for q in ps})
            used |= set(cs)
            v += [int(sends), ci, ch["nw"], int(bool(sp.chans[ci]["blocks"])), ch["src"], len(cs), *cs, len(ps)]
            for q in ps:
                v += [cs.index(q[0]), *q[1:4], 0 if sends else q[5]]
        out[p] = [*v, -1, *(ci for ci in sp.links["gives"] if rec.chans[ci]["dst"] == rp), -1], names
    return out, [(ci, rec.chans[ci]["nw"]) for ci in sorted(used)], lost, (no, n)


def runtime(sp):
    """C++ for the runtime of a split that records or plays, before its steppers."""
    pos = sp._po_layout()
    at = ", ".join(f"{{-2, '{x[1]}'}}" if x[0] == "const" else "{-1, 0}" if x[1] in sp.played else f"{{{x[1]}, {pos[x[1], x[2]] + x[3]}}}" for x in sp.po)
    L = ["#include <algorithm>", "#include <sys/mman.h>", "#include <sys/stat.h>", "#include <fcntl.h>",
         "// the primary outputs: the partition of each bit (-1: not simulated here, -2: a constant), its place among what the partition puts out",
         f"static const int POT[][2] = {{{at or '{-1, 0}'}}};",
         "static const struct { const char* n; int w; } PON[] = {" + (", ".join(f"{{{json.dumps(pn)}, {w}}}" for pn, w in sp.outs) or '{"", 0}') + "};", OUTPUTS]
    if sp.records:
        L += [f'static const char *const RECKEY = "{key(open(os.path.join(sp.dir, "crossing.json")).read())}", *const RECPART = "";', RECORDER]
    if sp.played:
        rec = Recording(sp.play["from"])
        rec = Recording(sp.play["from"], simulated(sp, rec))
        L += [f'static const char *const RECKEY = "{rec.key}", *const RECPART = ".{simulated(sp, rec)}";', RECORDER]
        arrive = {}
        X = crossing(sp, arrive)
        L += [open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "wire.h")).read(),
              f"static constexpr int START = {2 + 2 * len({(ch['level'], ch['depth']) for ch in rec.chans if ch})};", *link(sp, rec, X, arrive), PLAYER]
        sp.tape, sp.needs, lost, sp.unchecked = table(sp, rec, X)
        if lost:
            sys.exit(f"{sp.design} [{os.path.basename(sp.dir)}]: {len(lost)} bit(s) from partitions that are to be played are not in the recordings of "
                     f"{os.path.basename(rec.dir)}: {', '.join(lost[:5])}")
        for n, of, what in ((sp.unchecked[0], sp.unchecked[1], "that the others get from here are not in the recording, and not compared with it"),
                            (sum(map(len, sp.links["lost"].values())), sum(r[1] for ci in sp.links["gives"] for r in rec.chans[ci]["runs"]),
                             f"that the others got in the recording are not there, and this program cannot be connected to theirs: {', '.join(x for v in sp.links['lost'].values() for x in v[:3])}")):
            if n:
                print(f"{sp.design} [{os.path.basename(sp.dir)}]: {n} of {of} bit(s) {what}", flush=True)
    return L


def starts(sp):
    """C++ for startValues(): this die has found the values that it starts with, for what it knows of the others. With them it goes on for some rounds."""
    return ["  for (static int n = 0; live && n < START;) { bool any = false; std::vector<Player*> q;",
            f"    for (int p : {{{', '.join(map(str, sp.played))}}}) q.push_back(static_cast<Player*>(mkp(p)));",
            "    for (Player* x : q) x->startSend(n);",
            f"    {{ int i = 0; for (int p : {{{', '.join(map(str, sp.played))}}}) if (q[i++]->startGet(n)) {{ todo[p] = 1; any = true; }} }}",
            "    for (Player* x : q) delete x;",
            "    n++; if (any) goto again; }"]


def player(sp, p):
    """The stepper of a partition that is played."""
    v, names = sp.tape[p]
    return [f"struct S{p} final : Player {{ S{p}() {{", f"  static const int v[] = {{{', '.join(map(str, v))}}};",
            "  static const char* const nm[] = {" + (", ".join(json.dumps(x) for x in names) or '""') + "};", "  lines(v, nm); } };"]


def serve(sp):
    "C++ for main(): in a connected run, the players belong to no thread (see serve in PLAYER)."
    return [f"  const std::vector<int> players{{{', '.join(map(str, sp.played))}}};",
            "  if (live) for (auto& m : mine) m.erase(std::remove_if(m.begin(), m.end(), [&](int p) { return std::count(players.begin(), players.end(), p) > 0; }), m.end());"]


def made(sp, ci):
    "C++ that makes the rings of a recorded channel to another die."
    by = [(c, v) for c, x in sorted(sp.taken.items()) for v in [[q for q in x if q[0] == ci]] if v] or [(-1, [])]
    out, fixed = [], [(bit, n, "Wire::CONST", f"{v}u") for w, bit, n, v, _ in sp.links["fixed"] if w == ci]
    for i, (c, v) in enumerate(by):
        ps = [(q[1], q[3], sum(x[3] for x in v[:j]), q[2]) for j, q in enumerate(v)] + fixed * (not i)
        out.append(f"ringMake(d, {ci}, {c}, {i}, {len(by)}, {{{', '.join('{%s, %s, %s, %s}' % p for p in sorted(ps))}}});")
    return out


def begin(sp):
    """C++ for main(): before the partitions are built, and when the values before the first clock edge are known."""
    a = ['  if (getenv("HDLPDES_PROCS")) { fprintf(stderr, "recordings are made and played in one process (no HDLPDES_PROCS)\\n"); return 2; }']
    sends, n = [ci for ci, ch in enumerate(sp.chans) if ch["src"] != ch["dst"]], len(sp.chans)
    if sp.played:
        sends, n = sp.links["gives"], 1 + max([*sp.links["gives"], *sp.links["needs"]], default=-1)
        k = sp.links
        rings = [x for ci in k["gives"] for x in made(sp, ci)] + [f"ringOpen(d, {ci}, {{{', '.join(f'{{{bit}, {n}}}' for bit, n in x)}}});" for ci, x in k["needs"].items()]
        a += [f'  const std::string playd = getenv("HDLPDES_PLAY") ? getenv("HDLPDES_PLAY") : {json.dumps(os.path.join(os.path.abspath(sp.play["from"]), "rec"))};',
              "  live = getenv(\"HDLPDES_LINK\"); check = (dump || sums) && !recd;",
              '  if (recd && !live) { fprintf(stderr, "HDLPDES_RECORD: the other dies are played, and what they send is recorded already\\n"); return 2; }',
              "  if (check || !live) playOpen(playd, {" + ", ".join(f"{{{ci}, {n}}}" for ci, n in sp.needs) + "});"] + \
            ["  fixeds = {" + ", ".join(f"{{{ci}, {bit}, {n}, {v}u, {json.dumps(nm)}}}" for ci, bit, n, v, nm in k["fixed"]) + "};"] * bool(k["fixed"]) + \
            ['  if (live) { const std::string d = getenv("HDLPDES_LINK");', *("    " + x for x in rings), "  }"]
    return a, [f"  if (recd) recOpen(recd, {{{', '.join(map(str, sends))}}}, {n});"]


def end(sp):
    """C++ for main(), when all partitions are done."""
    return ["  std::vector<const std::string*> pos; for (auto* p : P) pos.push_back(&p->po);"] + \
        ["  if (recd) recClose(recd, pos);"] + ["  if (check && !playSame(playd, P, pos)) return 5;"] * bool(sp.played)
