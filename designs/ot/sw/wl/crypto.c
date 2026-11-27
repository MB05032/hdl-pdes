// Workload "crypto": the entropy complex (entropy_src enabled; CSRNG and EDN0/EDN1 in boot mode),
// then per iteration AES-128 ECB over 16 blocks, SHA3-256 on KMAC, SHA-256 on HMAC, a CSRNG
// software generate, and an OTBN kernel (64 rounds of 256-bit add/xor/mulqacc).
// One short UART line per 8 iterations (counter, xor of all results, OTBN insn count), so
// the UART does not set the pace.
#include "ot.h"
static uint32_t buf[64];

// OTBN kernel (designs/ot/sw/wl/otbn_k.s, assembled with OpenTitan's otbn_as.py)
static const uint32_t otbn_k[] = {0x01ffeffb, 0x07bfc0ab, 0x1c8fc12b, 0x0031107b, 0x002080ab,
                                  0x0011617b, 0x282091bb, 0x0031012b, 0x00000073};

static void entropy_init(void) {
  R32(ENTROPY + 0x24) = MB4_T | MB4_T << 4 | MB4_T << 8 | MB4_F << 12 | MB4_F << 18 | MB4_F << 22;  // CONF
  R32(ENTROPY + 0x28) = MB4_F | MB4_F << 4;               // ENTROPY_CONTROL: route to CSRNG
  R32(ENTROPY + 0x20) = MB4_T;                            // MODULE_ENABLE
  R32(CSRNG + 0x14) = MB4_T | MB4_T << 4 | MB4_T << 8 | MB4_F << 12;   // CTRL: enable, sw app
  // The AST RNG model delivers a 4-bit sample every ~120 TL clocks: a FIPS seed would take
  // ~10^5-10^6 cycles. CSRNG and the EDNs instantiate with flag0 (no entropy), so the
  // engines run from the start while entropy_src keeps collecting in the background.
  R32(EDN0 + 0x18) = 1 | MB4_T << 8;                     // BOOT_INS_CMD: instantiate, flag0
  R32(EDN1 + 0x18) = 1 | MB4_T << 8;
  R32(EDN0 + 0x14) = MB4_T | MB4_T << 4 | MB4_F << 8 | MB4_F << 12;    // CTRL: enable, boot mode
  R32(EDN1 + 0x14) = MB4_T | MB4_T << 4 | MB4_F << 8 | MB4_F << 12;
}

static void csrng_cmd(uint32_t c) {
  waitfor(CSRNG + 0x2c, 2, 2, 0x20);                     // SW_CMD_STS.cmd_rdy
  R32(CSRNG + 0x18) = c;
  waitfor(CSRNG + 0x2c, 4, 4, 0x21);                     // cmd_ack
}
static uint32_t csrng_gen(void) {
  csrng_cmd(3 | 1u << 12);                               // generate, 1 block
  uint32_t x = 0;
  for (int i = 0; i < 4; i++) { waitfor(CSRNG + 0x30, 1, 1, 0x22); x ^= R32(CSRNG + 0x34); }
  return x;
}

static void aes_init(void) {
  waitfor(AES + 0x84, 1, 1, 0x30);                       // STATUS.idle
  uint32_t ctrl = 1 | 1u << 2 | 1u << 8 | 4u << 12;      // enc, ECB, 128, reseed per 8K
  R32(AES + 0x74) = ctrl; R32(AES + 0x74) = ctrl;        // shadowed
  for (int i = 0; i < 8; i++) { R32(AES + 0x04 + 4 * i) = 0x01020304u * (i + 1); R32(AES + 0x24 + 4 * i) = 0; }
}
static uint32_t aes_blocks(const uint32_t *p, int nblk) {
  uint32_t x = 0;
  for (int b = 0; b < nblk; b++) {
    waitfor(AES + 0x84, 16, 16, 0x31);                   // input_ready
    for (int i = 0; i < 4; i++) R32(AES + 0x54 + 4 * i) = p[4 * b + i];
    waitfor(AES + 0x84, 8, 8, 0x32);                     // output_valid
    for (int i = 0; i < 4; i++) x ^= R32(AES + 0x64 + 4 * i);
  }
  return x;
}

static void kmac_init(void) {
  uint32_t cfg = 2u << 1 | 1u << 16 | 1u << 19 | 1u << 24;   // L256, SHA3, EDN entropy, fast, ready
  waitfor(KMAC + 0x1c, 1, 1, 0x40);                      // sha3_idle
  R32(KMAC + 0x14) = cfg; R32(KMAC + 0x14) = cfg;
}
static uint32_t sha3_kmac(const uint32_t *p, int n) {
  R32(KMAC + 0x18) = 0x1d;                               // start
  for (int i = 0; i < n; i++) {
    while (R32(KMAC + 0x1c) & (1u << 15)) {}             // fifo_full
    R32(KMAC + 0x800) = p[i];
  }
  R32(KMAC + 0x18) = 0x2e;                               // process
  waitfor(KMAC + 0x1c, 4, 4, 0x41);                      // sha3_squeeze
  uint32_t d = R32(KMAC + 0x400) ^ R32(KMAC + 0x500);
  R32(KMAC + 0x18) = 0x16;                               // done
  return d;
}

static void otbn_load(void) {
  waitfor(OTBN + 0x18, 0xff, 0, 0x50);                   // idle after the initial secure wipe
  for (unsigned i = 0; i < sizeof otbn_k / 4; i++) R32(OTBN + 0x4000 + 4 * i) = otbn_k[i];
}
static uint32_t otbn_run(void) {
  R32(OTBN + 0x10) = 0xd8;                               // EXECUTE
  waitfor(OTBN + 0x18, 0xff, 0, 0x51);
  R32(OTBN + 0x0) = 1;
  return R32(OTBN + 0x24) | R32(OTBN + 0x1c) << 16;      // insn count, errors
}

int main(void) {
  io_init(0xffff);
  entropy_init();
  puts_("E\n");
  csrng_cmd(1 | MB4_T << 8);                             // instantiate, flag0
  puts_("C\n");
  aes_init();
  kmac_init();
  otbn_load();
  puts_("I\n");
  uint32_t x = 0x9e3779b9;
  for (int i = 0; i < 64; i++) buf[i] = x = xorshift(x);
  uint32_t sum = 0;
  for (uint32_t it = 0;; it++) {
    uint32_t a = aes_blocks(buf, 16);
    uint32_t k = sha3_kmac(buf, 64);
    uint32_t h = sha256_hmac(buf, 64);
    uint32_t r = csrng_gen();
    uint32_t o = otbn_run();
    for (int i = 0; i < 64; i++) buf[i] ^= a + k * (i + 1) + h;
    R32(GPIO + 0x14) = it;
    sum ^= a ^ k ^ h ^ r ^ o;
    if ((it & 7) == 7) { puthex(it, 4); putc_(' '); puthex(sum, 8); putc_(' '); puthex(o, 8); putc_('\n'); }
  }
}
