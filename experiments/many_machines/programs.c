// Endless loops for the four cores of OpenPiton 2x2. Every core has 224 KB of its own at BASE(h), filled by the image with random words.
typedef unsigned long u64; typedef unsigned int u32;
#define BASE(h) (0x80010000ul + (h) * 0x38000ul)
#if defined(CACHED)            // a hash over 4 KB: stays in the first-level cache
void prog(u64 h) { volatile u64 out; u64* a = (u64*)BASE(h); for (u64 x = 1;;) { for (int i = 0; i < 512; i++) x = (x ^ a[i]) * 0x9fb21c651e98df25ul + (x >> 29); out = x; (void)out; } }
#elif defined(MATMUL)          // product of two matrices of 48 x 48 doubles (54 KB)
#define D 48
void prog(u64 h) { double* A = (double*)BASE(h), *B = A + D * D, *C = B + D * D;
  for (int i = 0; i < 2 * D * D; i++) A[i] = (double)(i & 255) * 0.5;
  for (;;) for (int i = 0; i < D; i++) for (int j = 0; j < D; j++) { double s = 0; for (int k = 0; k < D; k++) s += A[i * D + k] * B[k * D + j]; C[i * D + j] = s; } }
#elif defined(SORT)            // quicksort of 4096 words (32 KB), copied fresh every time
static void qs(u64* a, long l, long r) { while (r - l > 12) { u64 p = a[(l + r) >> 1]; long i = l, j = r; while (i <= j) { while (a[i] < p) i++; while (a[j] > p) j--; if (i <= j) { u64 t = a[i]; a[i++] = a[j]; a[j--] = t; } }
    if (j - l < r - i) { qs(a, l, j); l = i; } else { qs(a, i, r); r = j; } }
  for (long i = l + 1; i <= r; i++) { u64 v = a[i]; long j = i - 1; while (j >= l && a[j] > v) { a[j + 1] = a[j]; j--; } a[j + 1] = v; } }
void prog(u64 h) { u64* s = (u64*)BASE(h), *a = s + 8192; qs(a, 0, 4095); for (u64 n = 0;; n++) { u64* q = s + (n & 1) * 4096; for (int i = 0; i < 4096; i++) a[i] = q[i]; qs(a, 0, 4095); } }
#elif defined(COPY)            // copies 96 KB
void prog(u64 h) { volatile u64* s = (u64*)BASE(h), *a = s + 12288; for (;;) { for (int i = 0; i < 12288; i += 4) { u64 w = s[i], x = s[i + 1], y = s[i + 2], z = s[i + 3]; a[i] = w; a[i + 1] = x; a[i + 2] = y; a[i + 3] = z; } } }
#elif defined(CHASE)           // follows a random chain through lines of 64 bytes (the image holds the chain)
void prog(u64 h) { u64* b = (u64*)BASE(h); volatile u64 out; u64 p = 0; for (;;) { for (int k = 0; k < 64; k++) p = b[8 * p]; out = p; (void)out; } }
#elif defined(SPMV)            // sparse matrix times vector: 1024 rows of 8 values per core, one vector of 32 KB for all cores (from the image)
void prog(u64 h) { double* v = (double*)BASE(h), *y = v + 8192; u32* c = (u32*)(y + 1024); double* x = (double*)(BASE(0) + 0x30000 - 0x8000);
  for (;;) for (int r = 0; r < 1024; r++) { double s = 0; for (int k = 8 * r; k < 8 * r + 8; k++) s += v[k] * x[c[k]]; y[r] = s; } }
#elif defined(SHARED)          // counts random keys in one table of 32 KB that all cores update
void prog(u64 h) { u32* t = (u32*)(BASE(0) + 0x30000 - 0x8000); u64* a = (u64*)BASE(h); for (;;) for (int i = 0; i < 2048; i++) { u64 k = a[i]; for (int j = 0; j < 4; j++) { __atomic_fetch_add(&t[k & 8191], 1, __ATOMIC_RELAXED); k = (k >> 13) * 0x9fb21c651e98df25ul; } } }
#endif
