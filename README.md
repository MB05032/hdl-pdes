<img src="assets/icon.svg" width="64" height="64" alt="">

# HDL PDES

**hdlpdes** is a research simulator that runs a hardware design as parallel discrete-event simulation
(PDES). Its current form uses **Verilator as the code generator and hdlpdes as the runtime**:

1. Partition a design at module instances.
2. Emit each partition as its own Verilog module and compile it with Verilator.
3. Run the compiled partitions under a **conservative Chandy–Misra–Bryant runtime**, with lookahead
   taken from the clocking of every boundary signal.

Every run is checked cycle by cycle against monolithic Verilator, and the results below come only
from runs that matched.

The goal was a measured win over the **best** Verilator configuration (1 thread or N threads) on a
recognizable design. That goal has been met on real SoCs. On the hardest one, Earl Grey, the margin was
narrow until change-gated functions (opt-in), which skip logic whose inputs have not changed:

| design | hdlpdes split (4 cores) | best Verilator | split vs best Verilator |
|---|---|---|---|
| Rocket Chip, 4 tiles (`rocket_s4`) | 129.3k cycles/s | 80.3k (4 threads) | **1.61×** |
| Rocket Chip, 8 tiles (`rocket_s8`)¹ | 62.3k cycles/s | 47.1k (4 threads) | **1.32×** |
| OpenTitan Earl Grey, 5 workloads (`ot_eg`) | 5.1k–6.4k cycles/s | 4.6k–5.8k (4 threads) | **1.07–1.10×** |
| Earl Grey, change-gated functions² | 8.5k–37.8k cycles/s | 4.6k–5.9k (4 threads) | **1.86–6.41×** |
| `clksoc_c8`: 4 dies on gated, divided, DFS and muxed clocks | 134k cycles/s | 104k (2 threads) | **1.29×** |
| `mdsoc_4x2`: 4 dies × 2 picorv32, equal clocks | 5.0× Verilator 1T | 1.14× Verilator 1T | **4.4×** |
| `systolic16`: 16×16 MAC array, row bands | 3.6× Verilator 1T | 1.68× Verilator 1T | **2.1×** |

¹ Measured before change-gated ico (below), which added 5.6% on `rocket_s4`.
² `HDLPDES_NBAGATE`: the same split with three single-threaded partitions, on 3 of the 4 cores. Rates
are steady state, cycles 150k–1M, after boot (the CPU starts at ~50k cycles). Most of the gain is
the gating itself: on one core the gated split already runs 1.24–3.81× Verilator 4T.

All measurements ran on a 4-core Intel i5-3450 (Ivy Bridge, no SMT, 1 MiB L2 total, 6 MiB L3) with
16 GB of RAM, under an exclusive CPU lease, using Verilator 5.032. Ratios are medians of 3–7 runs,
with Verilator measured in the same session, because Verilator's own rate drifts by about 4% between
sessions.

## Contents

- [What the numbers mean](#what-the-numbers-mean)
- [How it works](#how-it-works)
- [Cross-partition messaging](#cross-partition-messaging)
- [Detailed results](#detailed-results)
- [Quick start](#quick-start)
- [Runtime options](#runtime-options)
- [The interpreted Time Warp prototype](#the-interpreted-time-warp-prototype)
- [Designs](#designs)
- [Repository layout](#repository-layout)

## What the numbers mean

- **Rocket** is where the approach clearly wins. A 4-tile Rocket SoC split at tile boundaries runs
  1.61× faster than Verilator's own 4-thread mode. Partitions communicate through TileLink
  buffers, and combinational ready/valid paths through the crossbar re-evaluate only when a value
  actually changes.
- **Earl Grey** is the hard case. It is a real multi-clock SoC: clkmgr makes six clocks with root and
  per-block gates, and Verilator's own threads scale 2.2× on it. The best split
  (`designs/specs/ot_eg_cry3e0.json`) has three partitions on 1 + 1 + 2 Verilator threads. It beats
  Verilator 4T on all five workloads by 7–10%. It took several steps to get there:
  - per-bit boundary analysis;
  - derived-clock phases;
  - need sets;
  - change-gated ico.

  **Change-gated functions** (opt-in) change the picture. Only about 0.2% of Earl Grey's state
  changes in a cycle. Skipping the logic functions whose inputs did not change makes the same split,
  with single-threaded partitions, 1.9–3.9× Verilator 4T. Most of that is the gating, not
  parallelism. On one core the gated split is already 1.27–2.38× Verilator 4T. The same rewrite
  speeds up a monolithic model too: in the prototype, a gated monolith on one core ran within 10% of
  the gated split on one core. Three threads add 1.3–1.6× over one.
- **The synthetic multi-die designs** show the upper end. When dies are decoupled, per-partition
  compilation alone gives about 1.45×, because one die's code is shared by all dies. Parallel scaling
  adds the rest.
- **Where the approach does not win:**
  - dense lockstep dataflow cut badly (systolic16 with METIS: 0.7×);
  - partitions compiled from re-synthesized netlists instead of source RTL (0.04–0.24×);
  - multi-process TCP runs on one machine without lookahead (more than 100× slower than threads);
  - optimism on compute-bound splits (neutral to slightly slower);
  - change gating on small or coarse partitions (Rocket, clksoc, mdsoc: 1.1–2.5× slower per
    partition), which the profile therefore leaves ungated.

  All the work so far ran on a 4-core machine, so scaling beyond 4 cores is untested.

## How it works

```
partition spec ──► gsplit analysis ──► one Verilog module ──► Verilator ──► icogate,  ──► generated ──► xcheck vs
(instances → p)    (support, phases,    per partition          C++ model     nbagate      runtime.cpp     monolithic
                    loopbacks, need                                          rewrites     + models        Verilator
                    sets, channels)
```

- **Partitions are module instances** (`inst:` specs, `tools/ipart.py`, `tools/autopart.py`). The
  coarsest instances that lie in one partition are compiled from the original Verilog. Only the glue
  above them is flattened, and combinational glue moves to the partitions of the registers it feeds,
  replicated when it feeds several.
- **Boundary analysis** (`tools/gsplit.py`). Each output bit's support is traced per bit through the
  instance hierarchy. This covers the clocks of the flops in its fan-in, combinational paths through
  other partitions, primary inputs and reset class. The result gives each boundary bit a **phase**
  `(level, depth)`:
  - `level` is the derived-clock level of its driving flops;
  - `depth` is the number of combinational hops through other partitions in the same time step.
- **Derived clocks** (dividers, latch-based gates, run-time DFS dividers, clock muxes) may cross
  partitions. Three transformations keep each Verilator model from mixing levels in one `eval()`:
  - *Loopback:* a clock a partition derives for its own logic is cut and fed back through a channel
    to that same partition.
  - *Expansion:* a clock manager that clocks its own registers with its divided clocks is expanded.
  - *Duplication:* a flop-free clock mux is copied into the partitions that use it.
- **Change-gated ico** (`tools/icogate.py`). Verilator 5.032 reruns a model's whole
  input-combinational region on every `eval()`. The gate post-processes the generated C++ and slices
  the ico code per statement. Inputs whose forward cone is at most 1% of the region are "small". When
  no "big" input changed since the last eval, the first ico iteration runs only the small inputs'
  slice. The slice is a forward/backward fixpoint, so multiply-written values such as FSM defaults
  stay exact. On Earl Grey's OTBN partition this cut 494k to 333k TSC per cycle; on Rocket it added
  5.6%.
- **Change-gated functions** (`tools/nbagate.py`, `HDLPDES_NBAGATE`, off by default). Verilator
  runs every logic function whose trigger fired, whether or not anything it reads has changed. On
  Earl Grey about 0.2% of the state words change in a cycle. The rewrite runs a function only if a
  value it reads changed since its last run, or another function overwrote a value it writes:
  - A statement-level pass finds what each generated function reads before writing it. A function
    that calls anything not known to be pure runs whenever triggered.
  - A run saves what the function writes, calls it, compares, and marks the readers of what changed.
    Values are laid out by the set of functions that write them, so a function's outputs are a few
    runs of 32-byte blocks. Writes to memories over 2 KB set a flag instead.
  - Act triggers are evaluated per group that shares previous-value variables, and only for groups
    whose inputs changed.
  - Both evaluation paths are kept and chosen per partition at run time. `gsplit.py profile` with
    the flag measures both and saves the cheaper one per partition. Small, busy partitions are
    slower gated.
  - The gate state lives in Verilator's root object, so checkpoints and shared partition classes
    carry it.
- **Exactness check.** `gsplit.py xcheck` compares every primary output of every cycle with
  monolithic Verilator. Every feature on this list is on by default only after Rocket, Earl Grey and
  the regression list matched.

## Cross-partition messaging

This section describes the best Earl Grey split, `ot_eg_cry3e0`, as a concrete example.

**Channels.**
- Boundary bits are grouped into channels keyed by (sender, receiver, phase): 20 channels and
  15,434 bits for cry3e0.
- Clock-carrying ports get channels of their own.
- A cut is rejected only when dependencies form a cycle within one phase.

**Transport.**
- Within a process, each channel is a lock-free single-producer, single-consumer ring of 1024
  slots, with the producer and consumer counters on separate cache lines.
- A slot is `{c, h, changed, words[nw]}`:
  - `c` is the time the values took effect;
  - `h` is the **horizon**, the sender's promise that nothing changes before it;
  - `changed` is a flag;
  - `words` holds the packed boundary bits.
- **Sending:** the sender packs its ports, `memcmp`s them against the last message to set `changed`,
  and release-stores the producer index. Unchanged messages are still sent, because they carry the
  horizon (CMB's null messages).
- **Receiving:** the receiver skips unchanged slots and writes an input only when its value differs.
  It marks the partition pending only if something changed, so an eval whose only purpose is to
  absorb inputs is skipped when there is nothing to absorb.

**Lookahead.**
- Time is counted in half clock periods `r`. A sender's rising-edge message has `h = t + 2r`.
- A receiver's falling edge at `t + r` waits for and applies its senders' rising-edge-`t` messages.
  Its next rising edge at `t + 2r` needs no wait, and its flops sample what Verilator's would.
- So the effective lookahead is half a cycle, with two synchronization points per cycle and no
  global barrier.

**Phases.**
- After the edge eval, a partition walks the step's phases in order. At each phase it waits only
  for its **need set**: the input channels that the logic evaluated in that phase can sample.
- It then applies those channels' current messages, re-evaluates if anything changed, and publishes
  that phase's outputs.
- This resolves combinational paths between partitions and same-step derived-clock sampling
  exactly, without rollback.

**Scheduling.**
- Runtime threads own fixed partitions and step them round-robin. A step returns when an input
  horizon blocks it, and an idle thread spins with `_mm_pause`.
- Busy-waiting needs a dedicated core per thread, so oversubscribing costs 10–20×.

**Traffic.** On the base workload, cry3e0 sends 20 messages per cycle, and about 10% of them change any value. The widest channels (2,769 and
2,200 bits) changed 14 and 12 times in 100k cycles. Transport costs little next to evals of
300–500k TSC per partition per cycle. The cycle rate is set by the critical chain: the sender's
rising eval, its publish, the receiver's falling eval and the phase re-evals. In cry3e0 that chain
runs through the 2-thread partition p2 (CPU, crossbars, peripherals).

**Also built.** These features were also built but are not used by cry3e0:
- multi-process mode over TCP, with frames batched to a declared lookahead and runs of unchanged
  messages run-length encoded;
- optimistic execution, with checkpoints taken as a Verilator root `memcpy`, speculation on unchanged
  or predicted inputs, and causal release of outputs;
- deferred inputs.

## Detailed results

### OpenTitan Earl Grey

Earl Grey is built at release `Earlgrey-PROD-M6` from OpenTitan's Verilator chip top
(`tools/gen_ot.py`). The workloads are our own ROM programs (`designs/ot/sw/wl/`), swapped without
a rebuild (`tools/ot_workload.py`). Runs were 400k cycles each, median of 3, against Verilator 4T,
which is the best Verilator configuration on every workload (1T 2.2–2.5k, 2T 3.3–3.9k, 4T 4.6–5.9k
cycles/s; cry3e0 runs 5.1k on `crypto` to 6.4k on `idle`):

| workload | what runs | cry3c, ico ungated | cry3c, ico gated | **cry3e0, gated** |
|---|---|---|---|---|
| `crypto` | AES, KMAC, HMAC, CSRNG, OTBN every iteration | 1.017× | 1.054× | **1.092×** |
| `periph` | fast UART with RX, GPIO, peripheral-crossbar reads | 0.987× | 1.045× | **1.066×** |
| `cpu` | SRAM sorting only | 1.005× | 1.051× | **1.099×** |
| `idle` | WFI with timer wakeups | 0.971× | 1.092× | **1.095×** |
| `base` | boot, sort, SHA-256, timer, GPIO, UART | 0.995× | 1.046× | **1.092×** |

The ungated column comes from a separate session from the two gated columns.

Earl Grey took several steps to reach parity and then a win. Each row is a different split or
runtime change:

| step | vs Verilator 4T |
|---|---|
| 4-way clock-domain split | 0.47× |
| crypto / rest, 2 Verilator threads each | 0.90× |
| three-way split with Verilator threads (`cry3`) | 0.93× |
| derived-clock samplers placed with their sources, loopbacks kept (`cry3c`) | 0.94× |
| need sets: phases wait only on channels they actually sample | 1.00–1.05× |
| change-gated ico | 1.05–1.09× |
| rebalanced with gated costs (`cry3e0`) | **1.07–1.10×** |
| change-gated functions, single-threaded partitions (opt-in) | **1.86–6.41×** |

**Change-gated functions** (`HDLPDES_NBAGATE`, `tools/nbagate.py`). The gated split is cry3e0 with
every partition on one Verilator thread, on 3 runtime threads. The profile chose gating for all
three partitions. All five workloads are exact against Verilator over 1M cycles.

Each configuration ran for 150k and for 1M cycles, 3 times each, rotating the order, with one
exclusive lease per workload and Verilator 4T in the same lease. The steady-state rate is
850k / (median time for 1M − median time for 150k): cycles 150k–1M, by which point every workload
is in its main loop (UART timeline: `crypto` finishes setup at 54k cycles, the first `base`
iteration ends at 145k). Boot flatters gating slightly on the active workloads (first 150k cycles:
1.99–2.15×) and understates it on `idle`, which sleeps more once it runs.

| workload | Verilator 4T, steady | cry3e0 ungated (1 + 1 + 2 Verilator threads) | gated, 3 threads, first 150k | **gated, 3 threads, steady** | gated, 1 core, steady |
|---|---|---|---|---|---|
| `crypto` | 4.57k cycles/s | 1.08× | 1.99× | **1.86×** | 1.24× |
| `periph` | 4.98k | 1.08× | 2.15× | **2.02×** | 1.59× |
| `cpu` | 4.61k | 1.11× | 2.04× | **1.92×** | 1.58× |
| `idle` | 5.91k | 1.10× | 3.89× | **6.41×** | 3.81× |
| `base` | 4.78k | 1.09× | 2.04× | **1.96×** | 1.58× |

Over whole 1M-cycle runs the gated split is 1.88–2.04× (`idle` 5.82×); spreads were 0.3–2.9%.
The single-core column is one run per workload. Per partition (TSC per cycle on `base`, gated vs
ungated): p0 50k vs 413k, p1 187k vs 352k, p2 116k vs 592k. Between 34% and 63% of the function runs
that remain still change nothing. p1 (AES, KMAC, CSRNG, keymgr) now has 53% of the eval time, so the
split is due for rebalancing.

Lessons that carry over to other designs:
- A partition's cost is (evals per cycle) × (eval cost).
- Each extra eval pays a fixed cost for input logic.
- The number of evals is decided by structure: same-step samplers that cross partitions,
  derived clocks, and combinational paths that are actually active.
- Wall time follows the critical chain of evals within a cycle, not the busiest partition.

The rules in `tools/autopart.py --rules` find the right structure from the design alone. Choosing
among good candidates still takes a build and a measurement. See
[docs/ROADMAP.md](docs/ROADMAP.md) (Progress) for the full record.

### Rocket Chip

These are pre-generated multicore Rocket Chip SoCs (LiteX configurations) with a synthesizable harness
(`tools/gen_rocket.py`). They are partitioned at module instances; the best `rocket_s4` partition is
`designs/specs/rocket_s4_008.json`. All runs used 4 threads and every one was exact:

| step (`rocket_s4`) | cycles/s | vs Verilator 4T |
|---|---|---|
| Verilator 1T / 4T | 39k / 80k | |
| first instance-level split | 83.7k | 1.04× |
| change-driven combinational phases | 109.1k | 1.38× |
| skipped no-op falling edges, unchanged-message flag | 125.4k | 1.57× |
| change-gated ico | **129.3k** | **1.61×** |

Two findings matter for partitioning in general:
- Static cost estimates are badly wrong on real designs. The uncore is about 38% of the design by
  cells and about 52% by profile, and it measures about 2× its profile once partitioned.
- Costs are not additive across partition-mates.

A measured local search found no gains beyond the ±4–5% measurement noise.

Change-gated functions do not pay on Rocket. Each partition runs 2–4 large generated functions per
cycle that nearly always change something. Saving and comparing their outputs (up to 10 KB per run)
costs more than skipping saves, so the profile keeps all four partitions ungated. Gated everywhere,
150k cycles on 4 threads take 1.62 s against 1.03 s.

### Synthetic multi-die and multi-clock designs

Runs used 4 threads, and speedups are over single-threaded monolithic Verilator
(`tools/gsplit_suite.sh`):

| design | partition | split | Verilator best |
|---|---|---|---|
| `mdsoc_4x2` | METIS / die boundary | 5.0× / 4.1× | 1.14× |
| `mdsoc_4x2`, die clocks 4:5:6:7 | die boundary | 2.4× | 0.60× |
| `mdsoc_4u` (dies of 1, 1, 2, 4 cores) | refined hierarchy / dies only | 3.3× / 2.2× | 1.12× |
| `picorv32_mc4` | METIS / core per partition | 3.2× / 2.7× | 0.74× |
| `systolic16` | row bands / METIS | 3.6× / 0.7× | 1.68× |

On these designs, balance beats cut size, and on dense dataflow the choice of cut decides
everything. A hand-built die-link split (`tools/split_run.py`) with link-latency windows reaches
5.7×. Over 4 TCP processes, lookahead batching plus run-length encoding take the LAT-16 link run
from 34.5 s to 2.0 s.

## Quick start

Prerequisites (Debian/Ubuntu): g++ ≥ 11, make, python3, Verilator 5.032 (icogate pattern-matches
this version's generated code), yosys, iverilog. Earl Grey also needs `riscv64-unknown-elf-gcc`;
`tools/gen_ot.py` fetches OpenTitan, fusesoc (in a venv) and sv2v.

```sh
sudo apt-get install -y g++ make python3 yosys iverilog verilator
make && make designs && make test       # interpreted kernels and their correctness sweep
```

**Run a split and check it against Verilator:**

```sh
python3 tools/gsplit.py info   mdsoc_2x2 partan:hier:4          # partitions, channels, phases
python3 tools/gsplit.py xcheck mdsoc_2x2 partan:hier:4 2000 --threads 1,4
python3 tools/gsplit.py bench  systolic16 'partan:band:row\[(\d+)\]:4' --threads 1,2,4
python3 tools/test.py --split                                   # regression list
```

**Rocket Chip:**

```sh
designs/third_party/rocket/fetch.sh && python3 tools/gen_rocket.py
python3 tools/gsplit.py xcheck  rocket_s4 inst:designs/specs/rocket_s4_008.json 30000 --threads 1,4
python3 tools/gsplit.py bench   rocket_s4 inst:designs/specs/rocket_s4_008.json --threads 4
python3 tools/gsplit.py profile rocket_s4 inst:designs/specs/rocket_s4_008.json 20000 --threads 4
tools/costs.py rocket_s4 --cost vprof          # instance costs: static | vprof | fb
tools/ipart.py rocket_s4 --k 4 --algo vprof+2 --out p.json
```

**OpenTitan Earl Grey** (the first build takes about 10 minutes and 2 GB for monolithic Verilator; the
split analysis needs about 6.5 GB):

```sh
python3 tools/gen_ot.py                                        # fetch, boot images, plain Verilog
python3 tools/ot_workload.py build && python3 tools/ot_workload.py use crypto
python3 tools/verilator_ref.py bench ot_eg --threads 1,2,4
HDLPDES_VTHREADS=1,1,2 python3 tools/gsplit.py xcheck ot_eg inst:designs/specs/ot_eg_cry3e0.json 150000 --threads 3
HDLPDES_VTHREADS=1,1,2 python3 tools/gsplit.py bench  ot_eg inst:designs/specs/ot_eg_cry3e0.json --threads 3
python3 tools/cdcmap.py ot_eg --spec designs/specs/ot_eg_cry3e0.json   # same-step samplers crossing the split
# change-gated functions: single-threaded partitions, built in ot_eg_cry3e0_inst_gated
HDLPDES_NBAGATE=1 python3 tools/gsplit.py xcheck  ot_eg inst:designs/specs/ot_eg_cry3e0.json 150000 --threads 3
HDLPDES_NBAGATE=1 python3 tools/gsplit.py profile ot_eg inst:designs/specs/ot_eg_cry3e0.json 20000 --threads 3
HDLPDES_NBAGATE=auto python3 tools/gsplit.py bench ot_eg inst:designs/specs/ot_eg_cry3e0.json --threads 3
```

`HDLPDES_VTHREADS=1,1,2` with 3 runtime threads needs 4 free cores. Both the runtime and
Verilator's workers busy-wait, so oversubscription is 10–20× slower. `profile` with
`HDLPDES_NBAGATE` set runs gated and ungated and saves the faster choice per partition, which
`HDLPDES_NBAGATE=auto` then uses.

## Runtime options

Most options are environment variables, read when the split is generated or when it runs.

| variable | effect |
|---|---|
| `HDLPDES_VTHREADS=a,b,…` | Verilator threads per partition (build time) |
| `HDLPDES_ICOGATE=0` | disable change-gated ico (on by default) |
| `HDLPDES_NBAGATE=1` (or `a,b,…`, `auto`) | change-gated functions. At build time: a separate `_gated` build whose single-threaded partitions get both evaluation paths. At run time: gated or not, for all partitions or per partition; `auto` is the choice `profile` saved |
| `HDLPDES_PROF=1` | per-partition eval cost, evals per cycle, idle time, per-channel message and change counts |
| `HDLPDES_PROCS=a,b,…` | map partitions to processes connected over TCP |
| `HDLPDES_OPT=1` (`_OPT_D`, `_OPT_MAXSTATE`) | optimistic execution with checkpoint and rollback |
| `HDLPDES_DEFER=1` | apply rising-edge-only inputs just before the next rising edge |
| `HDLPDES_PRUNE_LOOPBACKS=1` | drop loopbacks that no same-step sampler needs (kept by default) |
| `HDLPDES_FULL_NEED=1` | wait for every lower phase instead of need sets |
| `HDLPDES_CKPT_TEST=N` | save, run ahead and restore every N cycles (rollback test) |
| `HDLPDES_SEED_FROM=dir` | reuse a previous build's expansion rounds (cuts a build to about 15–40 min) |

## The interpreted Time Warp prototype

The project started as an interpreted simulator with an **optimistic (Time Warp)** kernel, following
the WARPED/WARPED2 kernels from Philip Wilsey's group at the University of Cincinnati. The kernel
provides:
- speculative execution;
- rollback through incremental state saving;
- aggressive and lazy cancellation;
- GVT and fossil collection;
- bounded optimism.

It is still built by `make` and covered by `make test`:

- **Front end:** Verilog → Yosys → flat gate netlist or word-level RTL netlist, or ISCAS'89 `.bench`.
- **Kernels:** a sequential reference and a multi-threaded Time Warp kernel. Each runs over a
  gate-level (3-valued) or word-level (64-bit, 2-state) model, with event-driven or levelized RTL
  scheduling.
- **Partitioners:** round-robin, random, DFS chunks, fan-in cones, and multilevel min-cut
  (METIS-style), optionally weighted by profiled activity.
- **Benchmarks:** `tools/bench.py` (suites `scaling`, `partition`, `cancel`, `window`, `lps`, `gvt`,
  `sched`, `rtlopt`) and an HTML report from `tools/report.py`.

Results on 4 threads, all bit-identical to the sequential kernel:

- **Gate level:** 1.22–2.47× over its own sequential kernel (crc_bank 2.47×, mac4 2.19×, ISCAS
  s38417 1.55×). Partitioning dominates: round-robin is 2–5× *slower* than sequential.
- **RTL:** 0.68–2.90× (crc_bank 2.90×, picorv32_mc4 2.18×). Levelized scheduling is essential, and
  lazy cancellation matters much more than at gate level.
- **Against Verilator:** single-threaded Verilator is 10–120× faster than the interpreted kernel.
  That is why the project moved to compiled partitions. [docs/ROADMAP.md](docs/ROADMAP.md)
  explains that decision.

```sh
build/hdlpdes sim designs/netlists/mac4.net --cycles 3000 --kernel tw --threads 4 --verify
build/hdlpdes sim designs/netlists/picorv32_mc4_rtl.net --cycles 20000 --kernel tw \
    --threads 4 --cancel lazy --window-cycles 16 --verify
python3 tools/bench.py --out results/myrun && python3 tools/report.py results/myrun
```

See [docs/DESIGN.md](docs/DESIGN.md) for how PDES concepts map onto HDL simulation, and
[docs/NETLIST_FORMAT.md](docs/NETLIST_FORMAT.md) for the netlist format.

## Designs

| design | origin | character |
|---|---|---|
| `ot_eg` | OpenTitan Earl Grey `Earlgrey-PROD-M6` (fetched) + `tools/gen_ot.py` | Ibex, crossbars, OTBN, KMAC, AES, HMAC, CSRNG/EDN/entropy_src, keymgr, lc/otp, ~30 peripherals; 6 clocks from clkmgr with root and block gates |
| `rocket_s4`, `rocket_s8` | Rocket Chip LiteX configs (fetched) + `tools/gen_rocket.py` | 4 / 8 tiles, TileLink system bus, broadcast coherence, AXI memory; per-hart loops, shared atomic counter, MMIO |
| `clksoc*` | `tools/gen_clksoc.py` + picorv32 | 4 dies on gated main, gated ÷2, DFS and muxed clocks, async links |
| `mdsoc_DxC` | `tools/gen_mdsoc.py` + picorv32 | D dies × C cores, one clock per die, die-to-die links (async FIFOs, serializer, pipelined link); `--txn` and `--lookahead` variants |
| `picorv32_mc4`, `picorv32_rand` | `designs/rtl` + picorv32 | four / one RV32IM cores running random valid instructions |
| `systolic8`, `systolic16` | `designs/rtl` | output-stationary systolic MAC arrays |
| `mac4`, `fir16`, `crc_bank` | `designs/rtl` | arithmetic lanes, FIR tap chain, 32 independent CRC engines |
| `s9234` … `s38584` | ISCAS'89 | classic parallel logic-simulation benchmarks (interpreted kernels only) |

Third-party sources and licenses are listed in
[designs/third_party/README.md](designs/third_party/README.md). OpenTitan and Rocket are fetched
by script and are not stored in this repository.

## Repository layout

```
src/              C++20 interpreted simulator: netlist, models, sequential and Time Warp kernels, partitioners, CLI
tools/gsplit.py   partition analysis, per-partition Verilog, runtime generator, xcheck / bench / profile / predict
tools/icogate.py  change-gated ico rewrite of Verilator's generated C++
tools/nbagate.py  change-gated logic functions: rewrite of Verilator's generated C++
tools/            ipart.py, autopart.py, cdcmap.py, activity.py, costs.py, costmodel.py, costdata.py,
                  search.py, procmap.py (partitioning and cost models); gen_ot.py, ot_workload.py,
                  gen_rocket.py, gen_mdsoc.py, gen_clksoc.py (designs); verilator_ref.py (monolithic
                  reference); split_run.py (hand-built die split); bench.py, report.py, test.py, xcheck_*.py
designs/specs/    partition specs (instance → partition), including the best Earl Grey and Rocket splits
designs/rtl/      benchmark RTL; designs/ot/sw/ Earl Grey ROM workloads
docs/             ROADMAP.md (plan and the full record of results), DESIGN.md, NETLIST_FORMAT.md
build/, results/  generated (not tracked)
```
