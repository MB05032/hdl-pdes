<img src="assets/icon.svg" width="64" height="64" alt="">

# HDL PDES

**hdlpdes** is a prototype open-source HDL simulator, at gate level and at RTL
(word level), that partitions a design into logical processes and runs them in
parallel with **optimistic (Time Warp) synchronization**: speculative execution, rollback through incremental
state saving, aggressive or lazy cancellation, GVT, fossil collection, and bounded
optimism. The design follows the WARPED/WARPED2 kernels from Philip Wilsey's group
at the University of Cincinnati. It ships with partitioning algorithms, detailed
performance instrumentation, and a benchmark and report pipeline for measuring how
well parallelization works across real designs.

* **Front end:** Verilog → Yosys → flat gate netlist, or flat word-level RTL netlist
  (yosys coarse-grain cells: arithmetic, muxes, comparators, registers, memories);
  or ISCAS'89 `.bench`.
* **Kernels:** a lean sequential reference and a multi-threaded (shared-memory) Time
  Warp kernel, both templates over a gate-level (3-valued) or word-level (64-bit,
  2-state) model. RTL can run event-driven (delta cycles) or **levelized** (zero-delay
  cells in level order within each LP; only flops and LP boundaries take a delta).
* **RTL-specific Time Warp:** straggler absorption at register inputs, local
  per-LP optimism windows, flop-aware partitioning.
* **Partitioners:** round-robin, random, DFS-chunk, fan-in cone, and multilevel
  min-cut (METIS-style), optionally weighted by profiled switching activity.
* **Verified:** every parallel run must reproduce the sequential kernel's
  64-bit commit signature exactly. The gate-level kernel is cross-checked cycle by
  cycle against Icarus Verilog; the RTL kernel against the gate-level netlist of the
  same Verilog and against Verilator.

See [docs/ROADMAP.md](docs/ROADMAP.md) for the plan beyond this prototype, and
[docs/DESIGN.md](docs/DESIGN.md) for how PDES concepts map onto HDL
simulation, and [docs/NETLIST_FORMAT.md](docs/NETLIST_FORMAT.md) for the netlist
format.

## Quick start

```sh
# prerequisites (Debian/Ubuntu): g++ >= 11, make, python3; yosys + iverilog to (re)build
# designs; verilator for the RTL reference
sudo apt-get install -y g++ make python3 yosys iverilog verilator

make                 # builds build/hdlpdes
make designs         # designs/netlists/<d>.net (gate level) and <d>_rtl.net (RTL)
make test            # correctness sweep: Time Warp vs sequential, gate level and RTL
```

```sh
# design statistics
build/hdlpdes info designs/netlists/s38417.net

# sequential baseline
build/hdlpdes sim designs/netlists/mac4.net --cycles 3000

# Time Warp on 4 threads, check against sequential
build/hdlpdes sim designs/netlists/mac4.net --cycles 3000 --kernel tw --threads 4 --verify

# try other policies
build/hdlpdes sim designs/netlists/s38417.net --kernel tw --threads 4 --lps 8 \
    --partition multilevel --weights activity --cancel lazy --window-cycles 2 \
    --gvt-mode async --json run.json

# partition quality only
build/hdlpdes partition designs/netlists/s38417.net --lps 4 --partition cone

# cross-check the sequential kernel against Icarus Verilog
python3 tools/xcheck_iverilog.py designs/netlists/picorv32_rand.net 300

# RTL: levelized Time Warp on a 4-core picorv32 SoC, lazy cancellation
build/hdlpdes sim designs/netlists/picorv32_mc4_rtl.net --cycles 20000 --kernel tw \
    --threads 4 --cancel lazy --window-cycles 16 --verify

# multi-clock: a 2-die SoC with die clocks at 2:3 and a fast link clock
build/hdlpdes sim designs/netlists/mdsoc_2x2_rtl.net --cycles 5000 --kernel tw --threads 2 \
    --clock-ratio clk=2,clk_d1=3,clk_link=1 --cancel lazy --verify

# partition analysis (roadmap phase 1)
build/hdlpdes graph designs/netlists/mdsoc_2x2_rtl.net --out g.json --clock-ratio clk=2,clk_d1=3
python3 tools/partan.py g.json --k 2 --netlist designs/netlists/mdsoc_2x2_rtl.net \
    --clock-ratio clk=2,clk_d1=3 --simulate 20000

# RTL cross-checks: against the gate-level netlist, and against Verilator
python3 tools/xcheck_rtl.py designs/netlists/systolic8_rtl.net designs/netlists/systolic8.net 1000
python3 tools/verilator_ref.py xcheck picorv32_mc4 2000
python3 tools/verilator_ref.py bench picorv32_mc4 --threads 1,4

# compiled partitions (roadmap phase 2): one Verilator model per die, conservative
# runtime with lookahead = die-to-die link latency; checked against monolithic Verilator
python3 tools/split_run.py xcheck mdsoc_4x2 2000 --threads 0,4
python3 tools/split_run.py bench mdsoc_4x2 --threads 0,2,4
python3 tools/test.py --split                         # adds the split cross-checks

# any partition: one Verilator model per partition, generic conservative runtime
python3 tools/gsplit.py info   mdsoc_2x2 partan:hier:4     # partitions, channels, lookahead
python3 tools/gsplit.py xcheck mdsoc_2x2 partan:hier:4 2000 --threads 1,4
python3 tools/gsplit.py bench  systolic16 'partan:band:row\[(\d+)\]:4' --threads 1,2,4
tools/gsplit_suite.sh && python3 tools/gsplit_report.py results/split/gsplit.jsonl
```

## Benchmarking

```sh
python3 tools/bench.py --out results/myrun            # all suites, default designs
python3 tools/bench.py --suite scaling,partition --designs s38417,mac4 --reps 5
python3 tools/bench.py --designs rtl --verilator --out results/rtl   # RTL designs + Verilator
python3 tools/report.py results/myrun                 # → results/myrun/report.html
```

`bench.py` calibrates the cycle count per design (so the sequential run takes
about `--target-sec`), runs each configuration `--reps` times, and records the
median. It also rejects any run whose commit signature differs from the
sequential baseline. Suites:

| suite | sweeps |
|---|---|
| `scaling` | worker threads 1..N (LPs = threads) |
| `partition` | all partitioners, plus activity-weighted multilevel |
| `cancel` | aggressive vs. lazy cancellation |
| `window` | optimism window: 1, 2, 4, 8, 16 cycles, unbounded |
| `lps` | over-decomposition: N, 2N, 4N LPs on N threads |
| `gvt` | GVT period × {stop-the-world, asynchronous} |
| `sched` | RTL: levelized vs event-driven (delta-cycle) scheduling |
| `rtlopt` | RTL: straggler absorption, local optimism window, flop-aware partitioning |

The HTML report shows speedup and event-efficiency curves, heat tables per suite,
per-thread time breakdowns (execution / rollback / receive / GVT / idle),
committed vs. rolled-back events per LP, GVT progress over wall time, and a table
of every run.

## Results so far: gate level (4-core machine)

From `results/baseline` (7 designs, 189 parallel runs, all bit-identical to sequential;
speedup is relative to the sequential kernel, median of 3):

* **Best speedups on 4 threads:** crc_bank 2.47×, mac4 2.19×, s35932 1.71×,
  s38417 1.55×, s38584 1.54×, fir16 1.33×, picorv32_rand 1.22×.
* **Partitioning dominates everything else.** Round-robin and random partitions
  are 2–5× *slower* than sequential, because over 100% of committed events become
  messages. DFS, cone and multilevel cut traffic to ~1–15%. Weighting the
  multilevel partitioner by profiled activity is the best choice on 4 of 7
  designs.
* **Lazy cancellation** helps on every design with real rollback traffic, by up
  to +36% (fir16).
* **Async GVT** beats stop-the-world GVT on every design by 5–35%, but needs
  **adaptive optimism control**: without it, pathological partitions thrash
  (efficiency below 2%).
* **Over-decomposition** (more LPs than threads) hurts at this granularity.
  The fixed window size barely matters once the partitioning is good.
* **The ceiling** is single-LP Time Warp overhead: about 1.5× the sequential
  kernel's cost (incremental state saving, GVT, queues). Gate-level events are
  only ~30 ns of work. That makes coarser-grained (RTL / word-level) LPs the
  natural next step.

## Results so far: RTL (4-core machine)

From `results/rtl` (7 RTL designs + 5 gate-level counterparts, 265 parallel runs, all
verified; RTL speedups are relative to the levelized sequential kernel):

* **Best 4-thread speedups at RTL:** crc_bank 2.90×, picorv32_mc4 2.18×, mac4 1.54×,
  picorv32_rand 1.24×, systolic16 1.23×, systolic8 0.99×, fir16 0.68×. The same designs
  at gate level reach 1.6–2.9× (mac4 2.83×, systolic8 2.72×, picorv32_mc4 2.41×):
  gate-level netlists carry ~10–100× more events per cycle, so there is more work to
  hide synchronization behind.
* **Levelized scheduling is essential.** Delta-cycle (unit-delay) RTL Time Warp is
  1.2–4.4× slower than levelized on the same partition, because an LP otherwise runs
  ~10 tiny timesteps per clock phase.
* **Lazy cancellation matters much more at RTL** (picorv32_rand 0.48× → 1.22×,
  systolic8 0.60× → 0.94×): a rolled-back RTL phase usually regenerates identical
  boundary values.
* **Window:** small fixed windows are GVT-bound at RTL (each LP covers many cycles per
  GVT round); unbounded/large windows are best (mac4 0.86× at 16 cycles → 1.54×
  unbounded).
* **Absorption, local windows and flop-aware partitioning** are design dependent:
  flop-edge partitioning lifts picorv32_mc4 from 1.75× to 2.18× but halves
  picorv32_rand; local windows raise efficiency but usually cost speed.
* **Against Verilator:** single-threaded Verilator is 10–120× faster than hdlpdes's
  interpreted sequential kernel on these designs, and Verilator's own 4-thread mode is
  *slower* than 1 thread on all but systolic16 (1.7×). These designs are small for
  parallel RTL simulation; absolute competitiveness needs compiled LP code.

## Results so far: compiled partitions (4-core machine)

From `results/split` (`tools/split_report.py`): `mdsoc_4x2` (4 dies × 2 picorv32
cores) with link latency LAT = 2…32, one Verilator-compiled `die_half` per die under a
conservative runtime whose window is the link latency. All runs match monolithic
Verilator cycle by cycle. Speedups are over single-threaded monolithic Verilator.

| clocks | Verilator best (1/2/4 threads, no-inline) | split, 1 thread | split, 2 threads | split, 4 threads |
|---|---|---|---|---|
| all equal | 1.08–1.18× | 1.44–1.48× | 2.90–3.07× | 4.46–5.73× |
| dies 4:5:6:7, link 1 | 1.06–1.08× | 1.10–1.17× | 2.16–2.31× | 3.75–4.26× |

* Splitting alone wins ~1.45× (equal clocks): every die shares one compiled model, so
  the instruction working set is one die instead of four.
* With uneven die clocks the fastest die bounds the run (load imbalance); Verilator's
  multithreading collapses there (2 threads 0.6×, 4 threads 0.3×).
* Lookahead (LAT) barely matters within one machine. 4-thread numbers on a 4-core
  machine are noisy (±10%).

## Results so far: generic compiled partitions (4-core machine)

`tools/gsplit.py` turns any partition into one Verilator model per partition under a
conservative runtime whose lookahead comes from the clocking of each boundary signal
(see docs/ROADMAP.md). All runs match monolithic Verilator cycle by cycle. 4 threads,
speedup over single-threaded monolithic Verilator (`results/split/gsplit.jsonl`):

| design | partition | flow | split, 4 threads | Verilator best (2/4 threads) |
|---|---|---|---|---|
| mdsoc_4x2 | METIS / die boundary | rtl | 5.0× / 4.1× | 1.14× |
| mdsoc_4x2, die clocks 4:5:6:7 | die boundary / clock domain | rtl | 2.4× / 1.3× | 0.60× |
| mdsoc_4u (dies of 1,1,2,4 cores) | refined hierarchy / dies only | rtl | 3.3× / 2.2× | 1.12× |
| mdsoc_2x2 | core per partition (cuts inside dies) | rtl | 2.2× | 0.84× |
| picorv32_mc4 | METIS / core per partition | rtl | 3.2× / 2.7× | 0.74× |
| systolic16 | row bands / METIS | netlist | 3.6× / 0.7× | 1.68× |
| crc_bank | METIS | netlist | 0.20× | 0.21× |

* Balance matters more than cut size (mdsoc_4u), and on dense dataflow the choice of
  cut decides everything (systolic16: bands 3.6×, METIS 0.7×).
* Compiling partitions from source RTL costs nothing; re-synthesized netlists cost 4×
  on the picorv32 designs and 24× on crc_bank, which is why splitting inside modules
  is expensive.

## Results so far: real SoC, instance-level partitions (4-core machine)

Pre-generated multicore Rocket Chip with a synthesizable harness (fetch with
`designs/third_party/rocket/fetch.sh`, then `python3 tools/gen_rocket.py`), partitioned
at module instances by `tools/ipart.py` and run by `tools/gsplit.py` (`inst:` specs).
All runs match monolithic Verilator cycle by cycle (`results/scale/rocket.jsonl`):

| design | Verilator 1T | Verilator 2T / 4T | split 2T / 4T (best partition) |
|---|---|---|---|
| rocket_s4 (4 tiles) | 38.5k cycles/s | 1.63× / 2.08× | 1.22× / **3.26×** |
| rocket_s8 (8 tiles) | 18.9k cycles/s | 1.62× / 2.49× | 1.65× / **3.29×** |

At 4 threads the split is 1.57× (4 tiles) and 1.32× (8 tiles) faster than Verilator's
own multithreading, which does scale at this size (`results/scale/rocket_best.jsonl`).
Combinational paths through the interconnect run in per-step phases that evaluate only
when a boundary value actually changes; duplicating the interconnect logic into its
readers instead (`--expand-comb`) costs more than it saves on Rocket. See
docs/ROADMAP.md (Progress) for the findings: partition cost is evals per cycle × eval
cost, and costs are not additive across partition-mates.

```
tools/costs.py rocket_s4 --cost vprof                 # instance costs (static | vprof | fb)
tools/ipart.py rocket_s4 --k 4 --algo vprof+2 --out p.json
tools/gsplit.py xcheck  rocket_s4 inst:p.json 30000 --threads 1,4
tools/gsplit.py profile rocket_s4 inst:p.json 20000 --threads 4   # per-partition eval cost; feeds `fb`
tools/gsplit.py bench   rocket_s4 inst:p.json --threads 1,2,4
```

## Designs

| design | origin | gates | flops | character |
|---|---|---|---|---|
| `s38417`, `s38584`, `s35932`, `s9234` | ISCAS'89 | 6k–24k | 0.2k–1.7k | classic parallel logic sim benchmarks |
| `mac4` | `designs/rtl` | 7.8k | 416 | 4 independent 16×16 MAC lanes; arithmetic-heavy |
| `fir16` | `designs/rtl` | 4.9k | 463 | 16-tap transposed FIR; long tap chain |
| `crc_bank` | `designs/rtl` | 8.8k | 1,024 | 32 independent CRC-32 engines; embarrassingly parallel |
| `picorv32` | YosysHQ picorv32 | 10.6k | 1.6k | RV32 CPU core (random bus; traps quickly) |
| `picorv32_rand` | `designs/rtl` + picorv32 | 14.4k | 2.1k | RV32IM CPU executing random valid instructions; control-dominated |
| `picorv32_mc4` | `designs/rtl` + picorv32 | 56.8k | 8.3k | four `picorv32_rand` cores in a ring (each core's loads see its predecessor's last store) |
| `mdsoc_DxC` | `tools/gen_mdsoc.py` + picorv32 | 60k (2×2) | 9.7k (2×2) | D dies × C cores, one clock per die, die-to-die links (async FIFOs, serializer, pipelined link) on their own clock |
| `systolic8`, `systolic16` | `designs/rtl` | 35.6k (8×8) | 2.6k (8×8) | output-stationary systolic MAC arrays; nearest-neighbour traffic every cycle (16×16: RTL only) |
| `rocket_s4`, `rocket_s8` | Rocket Chip (LiteX config, fetched) + `tools/gen_rocket.py` | – | – | 4 / 8 Rocket tiles, TileLink system bus, broadcast coherence, AXI memory; each hart loops over a private array, a shared atomic counter and MMIO stores (no hdlpdes netlist: too large for the interpreter) |

Every Verilog design (all but ISCAS) also exists as a word-level RTL netlist,
`designs/netlists/<d>_rtl.net`:

| RTL netlist | cells | register bits | memories |
|---|---|---|---|
| `mac4_rtl` | 44 | 416 | – |
| `fir16_rtl` | 59 | 488 | – |
| `crc_bank_rtl` | 896 | 1,024 | – |
| `systolic8_rtl` / `systolic16_rtl` | 636 / 2,548 | 2,566 / 10,246 | – |
| `picorv32_rand_rtl` | 830 | 1,135 | 1 (register file) |
| `picorv32_mc4_rtl` | 3,345 | 4,668 | 4 |

Third-party sources and licenses: [designs/third_party/README.md](designs/third_party/README.md).

## Repository layout

```
src/            C++20 simulator (netlist, models, seq kernel, partitioners, Time Warp kernel, CLI)
tools/          synth.sh / synth_word.sh, yosys2net.py / yosys2wnet.py, bench2net.py, test.py,
                xcheck_iverilog.py, xcheck_rtl.py, verilator_ref.py, bench.py, report.py,
                gen_mdsoc.py (multi-die SoC generator), partan.py (partition analysis),
                split_run.py (hand-built die split), gsplit.py (any partition, compiled),
                gsplit_suite.sh / gsplit_report.py, gen_rocket.py (Rocket harness),
                costs.py (instance cost providers), ipart.py (instance-level partitioner)
designs/        RTL, third-party sources, Makefile, generated netlists
docs/           design notes and netlist format
results/        benchmark outputs (not tracked)
```
