// A ring in shared memory that takes messages from the program of one die to that of another (HDLPDES_LINK=DIR, see tools/boundary.py). One program
// writes, one reads. What a channel of the recorded split carries comes from several partitions of the die that sends it, and nobody waits for the last
// of them: what each of them sends has a ring of its own, DIR/<number of the recorded channel>.<part>, which says what bits are in it.
// tools/relay.cpp keeps the rings in the directories of two computers the same. The runtime of a split has this text in it; the relay includes it.
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
struct Wire {
  // what the two have to agree on: the split into dies (a hash), the run (its cycles, the seed, the half periods of the clocks). Then how many rings the
  // recorded channel has, and the size of this one: slots, their words, words of a message, pieces
  struct Run { char key[40]; uint64_t cycles, seed; int64_t ratio[32]; uint64_t parts, nr, st, nw, nb; };
  // the pieces in it, in their order in the recorded channel: n bits from bit `there` on. They are in a message from bit `here` on, and `from` is their
  // place in the channel that they come from. Or here is CONST: they never change, and `from` is their value
  struct Piece { uint64_t there, n, here, from; };
  static constexpr uint64_t CONST = UINT64_MAX;
  struct Head { uint64_t ready; Run run; alignas(64) std::atomic<uint64_t> prod; alignas(64) std::atomic<uint64_t> cons; alignas(64) uint64_t slots[]; };
  static constexpr uint64_t NOBODY = UINT64_MAX;                         // (in cons: nobody reads this ring)
  Head* h = nullptr; uint64_t nr = 0, st = 0; int nw = 0; std::string name;
  Piece* begin() const { return (Piece*)(h->slots + nr * st); }
  Piece* end() const { return begin() + h->run.nb; }
  const Piece* at(uint64_t bit) const { return std::partition_point(begin(), end(), [&](const Piece& p) { return p.there + p.n <= bit; }); }   // (the first one that ends behind it)
  // message i, for the i-th time at which the channel can change (the first one is the value before the first clock edge, time -1):
  // {i + 1 | time, next time, changed?, words[nw] if it changed}
  uint64_t* slot(uint64_t i) const { return h->slots + (i & (nr - 1)) * st + 1; }
  bool has(uint64_t i) const { return __atomic_load_n(slot(i) - 1, __ATOMIC_ACQUIRE) == i + 1; }
  void pub(uint64_t i) { __atomic_store_n(slot(i) - 1, i + 1, __ATOMIC_RELEASE); h->prod.store(i + 1, std::memory_order_release); }
  bool room(uint64_t i, uint64_t& seen) const { return i - seen < nr || i - (seen = h->cons.load(std::memory_order_acquire)) < nr || seen == NOBODY; }
  void fail() const { perror(name.c_str()); exit(2); }
  void map(int fd, size_t n) { void* m = mmap(nullptr, n, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0); close(fd); if (m == MAP_FAILED) fail();
    h = (Head*)m; }
  // the writer makes it (under another name, so that the reader finds all of it or nothing)
  void make(const std::string& path, Run x, const Piece* ps) { name = path; nr = x.nr; nw = (int)x.nw; st = x.st = (4 + x.nw + 7) / 8 * 8;
    const std::string t = path + ".new"; const int fd = ::open(t.c_str(), O_RDWR | O_CREAT | O_TRUNC, 0666);
    const size_t n = sizeof(Head) + nr * st * 8 + x.nb * sizeof(Piece);
    if (fd < 0 || ftruncate(fd, n)) fail();
    map(fd, n); h->run = x; std::copy(ps, ps + x.nb, begin()); if (rename(t.c_str(), path.c_str())) fail(); }
  // the reader waits for it
  void open(const std::string& path, double most) { name = path; int fd = -1;
    for (double s = 0; (fd = ::open(path.c_str(), O_RDWR)) < 0; s += 0.001) { usleep(1000);
      if (s > most) { fprintf(stderr, "%s: nobody has made this ring for %.0f seconds\n", path.c_str(), most); exit(2); } }
    struct stat s; if (fstat(fd, &s)) fail();
    map(fd, s.st_size); nr = h->run.nr; st = h->run.st; nw = (int)h->run.nw; }
};
