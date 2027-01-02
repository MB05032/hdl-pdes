// Keeps the rings of dies on two computers the same (HDLPDES_LINK=DIR, see tools/wire.h and tools/boundary.py): what a program here writes into
// DIR/<channel>.<part> appears in DIR/<channel>.<part> there, where the program of another die reads it, and the other way round. One TCP connection for each
// pair of computers, one of these programs at each end, a CPU for each of them while the simulation runs (with HDLPDES_CPUS=0 it has none, and sleeps
// when nothing comes). tools/connect.py starts them
//   g++ -std=c++20 -O2 -pthread tools/relay.cpp -o relay
//   relay DIR SEND GET PORT          waits for the other end          (SEND, GET: channels, e.g. 0,3,7)
//   relay DIR SEND GET PORT HOST     connects to it
// The two ends know each other by the name of the run, HDLPDES_RUN: whoever else comes to the port has to go, and does not learn it
// Another way to send messages (RDMA, MPI, a driver of your own) belongs here; the simulators do not change.
#include <arpa/inet.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <csignal>
#include <deque>
#include <thread>
#include <vector>
#include "wire.h"
static int sock = -1;
static void die(const char* x) { perror(x); exit(3); }
static bool readn(void* b, size_t n) { char* p = (char*)b; while (n) { const ssize_t g = read(sock, p, n); if (g <= 0) return false; p += g; n -= g; } return true; }
static void writen(const void* b, size_t n) { const char* p = (const char*)b; while (n) { const ssize_t g = write(sock, p, n); if (g <= 0) die("write"); p += g; n -= g; } }
static std::vector<int> list(const char* s) { std::vector<int> v; while (*s) { v.push_back((int)strtol(s, (char**)&s, 10)); if (*s) s++; } return v; }
static int64_t last(const Wire& w) { return (int64_t)w.h->run.cycles * 2 * w.h->run.ratio[0]; }
// What goes through the connection: {ring, n messages, the words that follow}, {ring, RING, the bytes that follow} and the head of a ring that is to be
// made, and {ring, READ, n}: n messages have been read there. No more is sent than fits into the ring at the other end. Otherwise a ring that is ahead
// could stop the connection, with the messages behind it for which its reader waits
struct Frame { uint32_t ch, part; uint64_t n, size; };
static constexpr uint64_t RING = UINT64_MAX, READ = UINT64_MAX - 1;
struct Way { uint32_t ch, part; Wire w{}; std::atomic<uint64_t> read{0}; std::atomic<bool> full{false}; uint64_t at = 0, told = 0; int64_t t = -1;
  std::string file() const { return std::to_string(ch) + "." + std::to_string(part); } };
// the rings in one direction. Those of a channel are known when one of them is, and nobody looks at them before all are there
struct Ways { std::deque<Way> v; std::atomic<bool> all{false}; size_t left = 0;
  explicit Ways(size_t channels) : left(channels) { all = !left; }
  void add(Way& x) { const Wire::Run& r = x.w.h->run; if (!x.part) left += r.parts - 1;
    if (!r.nw) x.full = true;                                              // (only constants: they are in its head)
    if (!--left) all.store(true, std::memory_order_release); }
  Way* find(const Frame& f) { for (Way& x : v) if (x.ch == f.ch && x.part == f.part) return &x; return nullptr; } };

int main(int argc, char** argv) {
  if (argc < 5) { fprintf(stderr, "relay DIR SEND GET PORT [HOST]\n"); return 2; }
  const std::string d = std::string(argv[1]) + "/"; const std::vector<int> s_ = list(argv[2]), g_ = list(argv[3]); const int one = 1;
  Ways send(s_.size()), get(g_.size()); std::atomic<bool> stop{false}; signal(SIGPIPE, SIG_IGN);
  const bool own = !getenv("HDLPDES_CPUS") || atoi(getenv("HDLPDES_CPUS"));
  char me[32] = "", you[32]; if (const char* e = getenv("HDLPDES_RUN")) snprintf(me, sizeof me, "%s", e);
  const auto known = [&](bool first) { timeval t{5, 0}; setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof t);
    const auto say = [&] { return write(sock, me, sizeof me) == sizeof me; };
    if ((first && !say()) || !readn(you, sizeof you) || memcmp(me, you, sizeof me) || (!first && !say())) return false;
    t.tv_sec = 0; setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof t); return true; };
  if (argc > 5) { addrinfo hint{}, *a = nullptr; hint.ai_socktype = SOCK_STREAM; if (getaddrinfo(argv[5], argv[4], &hint, &a) || !a) { fprintf(stderr, "%s: unknown\n", argv[5]); return 3; }
    const addrinfo* b = a;
    for (int i = 0;; i++) { sock = socket(b->ai_family, SOCK_STREAM, 0); if (!connect(sock, b->ai_addr, b->ai_addrlen) && known(true)) break;
      close(sock); if (i > 6000) die(argv[5]); usleep(10000); b = b->ai_next ? b->ai_next : a; } }
  else { const int ls = socket(AF_INET, SOCK_STREAM, 0); sockaddr_in a{}; a.sin_family = AF_INET; a.sin_addr.s_addr = htonl(INADDR_ANY); a.sin_port = htons(atoi(argv[4]));
    setsockopt(ls, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one); if (bind(ls, (sockaddr*)&a, sizeof a) || listen(ls, 4)) die(argv[4]);
    for (;;) { if ((sock = accept(ls, nullptr, nullptr)) < 0) die(argv[4]);
      if (known(false)) break;
      close(sock); }
    close(ls); }
  setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof one);
  // from here: the messages, and how far those from there have been read
  std::thread out([&] { std::vector<uint64_t> b;
    for (int c : s_) for (uint32_t k = 0, n = 1; k < n; k++) { Way& x = send.v.emplace_back((uint32_t)c, k); x.w.open(d + x.file(), 600); n = x.w.h->run.parts; send.add(x); }
    for (const Way& x : send.v) { const Wire& w = x.w; const size_t n = (w.end() - w.begin()) * sizeof(Wire::Piece); const Frame f{x.ch, x.part, RING, sizeof(Wire::Run) + n};
      writen(&f, sizeof f); writen(&w.h->run, sizeof(Wire::Run)); writen(w.begin(), n); }
    for (uint64_t idle = 0; !stop;) { bool any = false, all = true;
      for (Way& x : send.v) { Wire& w = x.w; if (x.full || x.t >= last(w)) continue;
        all = false; b.assign(3, 0); uint64_t n = 0; const uint64_t r = x.read.load(std::memory_order_relaxed);
        for (; (r == Wire::NOBODY || x.at - r < w.nr) && n < w.nr && w.has(x.at); n++, x.at++) {
          const uint64_t* s = w.slot(x.at); b.insert(b.end(), s, s + 3 + (s[2] ? w.nw : 0)); x.t = (int64_t)s[1]; }
        if (!n) continue;
        w.h->cons.store(x.at, std::memory_order_release); const Frame f{x.ch, x.part, n, 8 * (b.size() - 3)}; memcpy(b.data(), &f, sizeof f); writen(b.data(), 8 * b.size()); any = true; }
      const bool got = get.all.load(std::memory_order_acquire); all &= got;
      if (got) for (Way& x : get.v) { if (x.full.load(std::memory_order_acquire)) continue;
          all = false; const uint64_t r = x.w.h->cons.load(std::memory_order_acquire); if (r == x.told || (r != Wire::NOBODY && r - x.told < x.w.nr / 4)) continue;
          const Frame f{x.ch, x.part, READ, r}; writen(&f, sizeof f); x.told = r; any = true; }
      if (all) break;
      if (any) idle = 0; else if (++idle > (own ? 1000 : 10)) { if (own) sched_yield(); else usleep(10); } }
    shutdown(sock, SHUT_WR); });
  // from there, until the other end has nothing more to say
  std::vector<uint64_t> b;
  for (Frame f; readn(&f, sizeof f);) {
    if (f.n == READ) { while (!send.all.load(std::memory_order_acquire)) usleep(10);
      if (Way* x = send.find(f)) x->read.store(f.size, std::memory_order_relaxed);
      continue; }
    b.resize(f.size / 8); if (!readn(b.data(), f.size)) break;
    if (f.n == RING) { if (std::find(g_.begin(), g_.end(), (int)f.ch) == g_.end()) { fprintf(stderr, "relay: the other end has other channels\n"); _exit(2); }
      Way& x = get.v.emplace_back(f.ch, f.part); Wire::Run r; memcpy(&r, b.data(), sizeof r);
      x.w.make(d + x.file(), r, (const Wire::Piece*)(b.data() + sizeof r / 8)); get.add(x); continue; }
    Way& x = *get.find(f); Wire& w = x.w; __atomic_store_n(&w.h->ready, 1, __ATOMIC_RELEASE); const uint64_t* p = b.data();
    for (uint64_t n = f.n; n--;) { const uint64_t k = 3 + (p[2] ? w.nw : 0); memcpy(w.slot(x.at), p, 8 * k); x.t = (int64_t)p[1]; w.pub(x.at++); p += k; }
    if (x.t >= last(w)) x.full.store(true, std::memory_order_release); }
  const bool ok = get.all && std::all_of(get.v.begin(), get.v.end(), [](const Way& x) { return x.full.load(); });
  if (!ok) stop = true;
  out.join();
  if (!ok) { fprintf(stderr, "relay: the other end has stopped\n"); return 4; }
  return 0; }
