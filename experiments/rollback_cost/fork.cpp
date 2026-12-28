// What a checkpoint costs if the simulator cannot be changed: fork() leaves a copy of the process behind, and the kernel copies every page of
// 4 KB that changes afterwards.    fork GB THREADS PAGES_PER_MILLE REPS
#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>
#include <vector>
#include <signal.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
static double now() { return std::chrono::duration<double>(std::chrono::steady_clock::now().time_since_epoch()).count(); }
static double mid(std::vector<double> x) { std::sort(x.begin(), x.end()); return x[x.size() / 2]; }
int main(int argc, char** argv) {
  const double GB = atof(argv[1]); const int T = atoi(argv[2]), mille = atoi(argv[3]), reps = atoi(argv[4]);
  const size_t pages = size_t(GB * 1e9 / 4096); char* const p = (char*)mmap(nullptr, pages * 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  if (p == MAP_FAILED) { perror("mmap"); return 1; }
  madvise(p, pages * 4096, MADV_NOHUGEPAGE); for (size_t i = 0; i < pages; i++) memset(p + i * 4096, int(i), 4096);
  std::vector<double> f, w, again, end; const size_t n = pages * mille / 1000;
  const auto touch = [&](unsigned seed) {                     // a word in each of n pages, evenly spread
    std::vector<std::thread> th; const double a = now();
    for (int t = 0; t < T; t++) th.emplace_back([=] { for (size_t i = t; i < n; i += T) { volatile char& x = p[(i * pages / n) * 4096 + seed % 4096]; x = x + 1; } });
    for (auto& x : th) x.join();
    return now() - a; };
  for (int r = 0; r < reps; r++) {
    const double plain = touch(r); double a = now(); const pid_t c = fork();
    if (c == 0) { pause(); _exit(0); }
    f.push_back(now() - a); w.push_back(touch(r)); again.push_back(plain);
    kill(c, SIGKILL); a = now(); waitpid(c, nullptr, 0); end.push_back(now() - a); }
  printf("{\"GB\": %.2f, \"threads\": %d, \"pages\": %zu, \"touched\": %zu, \"fork_ms\": %.2f, \"touch_plain_ms\": %.2f, \"touch_after_fork_ms\": %.2f, \"us_per_page\": %.3f, \"end_ms\": %.2f}\n",
         GB, T, pages, n, mid(f) * 1e3, mid(again) * 1e3, mid(w) * 1e3, mid(w) * 1e6 / n * T, mid(end) * 1e3); }
