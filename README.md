<img src="assets/icon.svg" width="64" height="64" alt="">

# HDL PDES

**hdlpdes** is a research simulator that runs a hardware design as parallel discrete-event simulation
(PDES). Its current form uses **Verilator as the code generator and hdlpdes as the runtime**:

1. Partition a design at module instances, by hand or automatically: `tools/autosplit.py` needs a
   design, a workload and a number of cores, and no knowledge of the design.
2. Emit each partition as its own Verilog module and compile it with Verilator.
3. Run the compiled partitions under a **conservative Chandy–Misra–Bryant runtime**, with lookahead
   taken from the clocking of every boundary signal.

Every run is checked cycle by cycle against monolithic Verilator, and the results below come only
from runs that matched.

The goal is a measured win over the **best** Verilator configuration on a recognizable design.
"Best" is the fastest configuration we measured: 5.032 (Debian), 5.054 (the latest release, on the two
large SoCs) and master (5.055-devel, 3dd6e3d), with 1, 2 and 4 threads, on the SoCs also with master's
`threads_group` hints. All splits in this table were found by `tools/autosplit.py`, with the same
options for every design:

| design | best Verilator¹ | automatic split¹ | speedup |
|---|---|---|---|
| OpenTitan Earl Grey, `base` | 16.9k | 125k | **7.40×** |
| OpenTitan Earl Grey, `cpu` | 16.9k | 153k | **9.02×** |
| OpenTitan Earl Grey, `crypto` | 16.9k | 103k | **6.08×** |
| OpenTitan Earl Grey, `periph` | 16.9k | 118k | **7.00×** |
| OpenTitan Earl Grey, `idle` | 17.5k | 224k | **12.82×** |
| Rocket Chip, 4 cores | 172k | 307k | **1.78×** |
| Rocket Chip, 8 cores | 107k | 157k | **1.47×** |
| XuanTie C910, 2 cores² | 5.3k | 16.9k | **3.21×** |
| XuanTie C906² | 55.9k | 175k | **3.13×** |
| OpenPiton, 4 tiles² | 25.2k | 48.5k | **1.93×** |
| VeeR EH1² | 168k | 252k | **1.51×** |
| Vortex GPU² | 153k | 339k | **2.21×** |
| XuanTie E906³ | 123k | 188k | **1.53×** |
| BlackParrot, 4 tiles³ | 21.5k | 144k | **6.71×** |
| `clksoc_c8`, 4 dies, 32 cores | 100k | 268k | **2.68×** |
| `mdsoc_4x2`, 4 dies, 8 cores | 285k | 1.45M | **5.09×** |
| `picorv32_mc4`, 4 cores | 688k | 2.69M | **3.91×** |
| `systolic16` | 1.64M | 2.97M | **1.82×** |
| `mesh16` | 1.67M | 3.43M | **2.06×** |

¹ Simulated cycles per second in steady state after boot, everything about one design in turns on a quiet
machine (`tools/speed.py`: each simulator runs until its two fastest runs agree within 1%, and their mean
counts): Rocket cycles 300k to 1.5M (eight cores: 500k), Earl Grey 150k to 400k, C910 50k to 217k, C906,
OpenPiton and BlackParrot 50k to 200–250k, E906 50k to 360k, EH1 and Vortex 50k to 610–650k, the synthetic
designs 10k to 400k–2M. Every split was compared with Verilator over the whole window, on the output pins in
every cycle and on the registers at the end. One bit differs, in JTAG logic of Earl Grey that nothing clocks
([why](docs/PARTITIONING.md#limits)).

² Added after the method was fixed, and no option was chosen for them. They still shaped the tools: each
showed a gap, which was closed for all designs, and three of them were among the seven on which the constants
of the function grouping were timed (see [docs/PARTITIONING.md](docs/PARTITIONING.md)).

³ Blind: tried only after the tools were finished, once, and nothing was changed for them.

Older numbers in this file are too favourable to the splits, by 1% for Earl Grey, 3% for Rocket and up to
25% for small designs: until December 23 our test bench for monolithic Verilator evaluated the model four
times per clock cycle, and one or two are enough. The table above and
[Automatic partitioning](#automatic-partitioning) use the corrected one.

All measurements ran on a 4-core Intel i5-3450 (Ivy Bridge, no SMT, 1 MiB L2 total, 6 MiB L3) with
16 GB of RAM, under an exclusive CPU lease. Verilator is measured in the same session as the splits,
because its own rate drifts by about 4% between sessions.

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

- **Two effects multiply.** The gate skips logic whose inputs did not change, and the partitions run in
  parallel. The same logic with the same gate in a single partition, on one core, shows the first alone: 1.0
  to 9.1 times the speed of Verilator with one thread (38.5 times while Earl Grey sleeps), 2.1 times in the
  geometric mean. Four partitions on four cores then run another 1.8 to 5.7 times as fast. Verilator's own
  threads give 1.0 to 4.0 times from one to four threads.
- **One long run or many short ones.** A regression can give every core a test of its own, in one gated
  partition. Four such copies simulate 1.5 times as many cycles per second together as the split on Earl Grey
  and the C910. On Rocket with eight cores, BlackParrot and `mdsoc_4x2` they reach only 0.83 to 0.92 of it,
  because there each partition gains from having a core's caches to itself. The split is 1.6 to 5.5 times as
  fast as four copies of Verilator with one thread together.
- **A split belongs to its program.** With programs that were not traced, every split stayed exact, but lost
  up to a third of its lead over Verilator (six programs on five designs; on OpenPiton the lead grew).
  `--names` traces several programs at once. One split for two programs was 4% to 6% slower than the special
  ones (two designs).
- **Earl Grey** wins mostly by the first effect. Only about 0.2% of its state changes in a cycle.
  The automatic split runs 6.1 to 9.0 times as fast as the best Verilator while the chip
  works, and 12.8 times while it sleeps.
- **Rocket** was a loss with hand-made splits (0.84×), because its cores change state every cycle and four
  tiles and an L2 do not divide by four. The automatic splits run 1.78 times (four cores) and 1.47 times
  (eight) as fast as the best Verilator, because the gate now skips groups of statements that rest in the same
  cycles, and no longer only whole functions.
- **The synthetic multi-die designs** show the upper end. When dies are decoupled, the split scales almost
  linearly.
- **The hand-made splits** took from hours (`systolic16`) to weeks (Earl Grey) of work by somebody who knew
  the design. The tool equals them where a design falls apart into equal pieces (0.97 to 1.01 times the
  speed), and beats them on `clksoc_c8` (1.45 times), Rocket (1.85 times) and Earl Grey (1.18 times in the
  mean of its programs: 1.14 to 1.54 times while the chip works, 0.75 times while it sleeps).
- **Where the approach does not win:**
  - a chip that sleeps: on Earl Grey's `idle`, nearly all that still runs is in one partition, so there is
    nothing to divide. One partition on one core runs 1.15 times as fast as the split on four, which has its
    messages to handle on top;
  - dense lockstep dataflow cut badly (an early split of `systolic16`: 0.7×);
  - partitions compiled from re-synthesized netlists instead of source RTL (0.04–0.24×);
  - multi-process TCP runs on one machine without lookahead (more than 100× slower than threads);
  - optimism inside one machine (neutral at best, 9–28% slower on Earl Grey; for its worth between
    machines see [docs/OPTIMISM.md](docs/OPTIMISM.md)).

  All the work so far ran on a 4-core machine, so scaling beyond 4 cores is untested.
- **"Best Verilator"** is the best over versions, thread counts and scheduling hints. Both sides were
  compiled with g++ `-O2`; clang and compiler PGO were not tried. Three published simulators (GSIM,
  RepCut and P²SIM) report more speed than Verilator on Rocket. They have not been measured here.
  [docs/RELATED_WORK.md](docs/RELATED_WORK.md) compares the approaches.

## How it works

```
partition spec ──► gsplit analysis ──► one Verilog module ──► Verilator ──► icogate,  ──► generated ──► xcheck vs
(instances → p)    (support, phases,    per partition          C++ model     nbagate      runtime.cpp     monolithic
                    loopbacks, need                                          rewrites     + models        Verilator
                    sets, channels)
```

- **Automatic partitioning** (`tools/autosplit.py`). Everything it needs to know about the design, it
  measures:
  1. *Units.* The instance tree is cut from the top down until no unit costs more than 6% of the design (for
     four cores, and less for more than four).
     Where instances are too small (hundreds of siblings) or too large (one flat module), the logic is
     read as a graph: what holds state, weighted by the logic it samples, with an edge for every bit that
     one reads of another. Recursive bisection (METIS) of that graph gives units that exchange little and
     that add up to larger pieces just as good. Units on a combinational cycle are merged.
  2. *Trace.* Every unit becomes a partition of its own, all in one build, and the workload runs once. In
     sampled windows the run records which functions every eval of every unit ran and which boundary
     values changed, how long each function takes, and how often each signal changes.
  3. *Search.* `tools/autosplit.cpp` replays the conservative runtime on that trace for any assignment of
     units to partitions: which ports cross and in which phase, what each partition evaluates when, and
     what it waits for. Simulated annealing on these replays looks for the least time per cycle. Nothing
     is compiled for it.
  4. *Check.* The best candidates are built, compared with monolithic Verilator over the whole measured
     window, and timed. The time that each partition spends in evals corrects the costs of its units, and the
     search runs again. At the end, two variants of the best split are tried: with instances made whole again
     whose units all lie in one partition, and without the change gate in partitions that are always busy.
     The trace run of step 2 is compared the same way: with every unit a partition, it is the
     hardest split of the design there is.
- **Partitions are module instances** (`inst:` specs; `tools/ipart.py` and `tools/autopart.py` are the
  earlier partitioners). The coarsest instances that lie in one partition are compiled from the original
  Verilog. Only the glue above them is flattened, and combinational glue moves to the partitions of the
  registers it feeds, replicated when it feeds several.
- **Boundary analysis** (`tools/gsplit.py`). Each output bit's support is traced per bit through the
  instance hierarchy, and per bit through word-wide logic, adders, muxes and memory read ports. The
  support covers the clocks of the flops in the bit's fan-in, combinational paths through other
  partitions, primary inputs and reset class. It gives each boundary bit a **phase** `(level, depth)`:
  - `level` is the derived-clock level of its driving flops;
  - `depth` is the number of combinational hops through other partitions in the same time step.
- **Cut** (`tools/cut.py`). The flat netlist falls apart into one module per partition. A boundary port has the bits
  that another partition reads and nothing else: eight cores that each drive a slice of one bus do not wait for each other.
- **Derived clocks** (dividers, latch-based gates, run-time DFS dividers, clock muxes) may cross
  partitions. These transformations keep each Verilator model from mixing levels in one `eval()`:
  - *Loopback:* a clock a partition derives for its own logic is cut and fed back through a channel
    to that same partition.
  - *Expansion:* a module that clocks registers of its own with a clock it derives is expanded.
  - *Duplication:* a flop-free clock mux, or the latch and the AND gate of a clock gate that is flattened,
    is copied into the partitions that use it.
  - Some clocks have no level of their own, such as that of a divider behind a clock mux whose select changes with the
    clock. What they clock is left to Verilator's own loop in one `eval()`. That is exact as long as it needs nothing that
    another partition changes in the same time step.
- **What cannot be apart.** The build refuses a cut in which a clock edge would need a value of the same moment from another
  partition too late: a combinational loop through partitions, or a latch in one of them that opens or closes at the same edge
  at which a register in another one takes or changes its data. It names the partitions, and `autosplit.py` merges them.
- **Order within a time step.** A value that mixes registers of two clock levels changes twice in one step.
  Where a flop samples it in between, the sender also publishes it after the lower level, on a channel of
  its own. Data inputs change right after a clock has fallen; where something can still sample their old
  values at that moment, they are events after those of all clocks. An asynchronous reset from another
  partition has no place in this order, because it would tie nearly every channel to the reset logic. The run
  reports how many words such a reset changed one clock edge late, and `"exact_resets": true` in the spec
  makes resets signals like any other, if the split allows it.
- **Before the first clock edge**, registers have the values their declarations give them, and logic in other
  partitions follows those. The runtime builds the partitions again until the values they exchange agree.
- **Verilator version** (`HDLPDES_VERILATOR`, default the `verilator` on the path). A build with
  another Verilator gets a directory of its own (suffix `_v<version>`). The runtime and both
  post-processing passes handle the code of 5.032 and of master (3dd6e3d, 5.055-devel). They are
  written for 5.050 and later, but no release in between has been tried. 5.032 gives a derived clock that is high from
  the start an edge at time 0. If a register on that clock then samples one in another partition, the split takes the
  value after that edge; newer versions have no such edge.
- **Change-gated ico** (`tools/icogate.py`, Verilator 5.032 only). Verilator 5.032 reruns a model's whole
  input-combinational region on every `eval()`. The gate post-processes the generated C++ and slices
  the ico code per statement. Inputs whose forward cone is at most 1% of the region are "small". When
  no "big" input changed since the last eval, the first ico iteration runs only the small inputs'
  slice. The slice is a forward/backward fixpoint, so multiply-written values such as FSM defaults
  stay exact. On Earl Grey's OTBN partition this cut 494k to 333k TSC per cycle; on Rocket it added
  5.6%. Verilator 5.050 and later detect input changes per input themselves, so the pass is off
  for them.
- **Change-gated functions** (`tools/nbagate.py`, `HDLPDES_NBAGATE`, off by default, on in automatic splits
  except in partitions that are faster without it, `"ungated"` in the spec). Verilator
  runs every logic function whose trigger fired, whether or not anything it reads has changed. On
  Earl Grey about 0.2% of the state words change in a cycle. The rewrite runs a function only if a
  value it reads changed since its last run, or another function overwrote a value it writes:
  - A statement-level pass finds what each generated function reads before writing it. A function
    that calls anything not known to be pure runs whenever triggered.
  - A run saves what the function writes, calls it, compares, and marks the readers of what changed.
    Values are laid out by the set of functions that write them, so a function's outputs are a few
    runs of 32-byte blocks. Writes to memories over 2 KB set a flag instead. The tables of one-hot
    decoders, which Verilator 5.050 and later clear and set entry by entry, count as changed when their
    index does.
  - Where a loop of more than 64 rounds assigns a memory (mostly a reset), Verilator does not unroll it and queues
    the assignments, which the pass does not follow. Such a model is made again with loops of up to 1,024 rounds
    unrolled. Beyond that the partition stays ungated.
  - The model measures itself, a few evals out of thousands. What only functions that run in nearly
    every eval read is not compared, they simply run again. If Verilator's own code is faster than
    all that, the model goes back to it until the next look. So one setting serves busy and sleeping
    workloads.
  - *Phased evaluation.* A partition evaluates several times per clock cycle, because the values of its
    neighbours arrive in phases, and Verilator evaluates all logic behind the inputs every time. The gate
    knows which ports each eval is about to publish. Between two clock edges it runs only the functions
    behind those. The rest stays marked and runs when an eval needs it, at the latest before the next edge.
  - *Loops.* Where Verilator sees a combinational loop, mostly one that no single bit closes, it cuts it at a
    variable and repeats the logic until that variable stays the same. The gate then repeats only the functions
    that depend on it.
  - The gate state lives in Verilator's root object, so checkpoints and shared partition classes
    carry it.
- **Functions by activity** (`tools/regroup.py`, for specs with a `rates` key; the automatic ones have it).
  Verilator emits the logic of a clock domain as a few long functions that mix all instances. Gating those,
  one changed input can cost 10,000 statements, and a quiet block next to a busy one costs its full price. This
  pass cuts the functions into statements and puts them together again. What rarely has to run is grouped by
  instance. For the rest, the trace says in which cycles every signal changed, so the price of a function is known: groups
  are joined only if running some of their statements in vain costs less than one more function.
- **Exactness check.** `gsplit.py xcheck` compares every primary output of every cycle with
  monolithic Verilator, and `autosplit.py` does that for every split before it times it: a simulation that
  has gone astray is often a fast one. The outputs of a chip show little of what goes on inside, so
  `xcheck --state` (`tools/statecheck.py`) also compares the registers and memories at the end of the run, bit by
  bit, and says how much of the design's state that covers. `autosplit.py` does that for the split it returns. A split whose boundary
  signals form a combinational loop within one phase cannot run conservatively, and the build refuses it.
- **Random designs** (`tools/fuzz.py`). Real designs use few of the things that can go wrong at a cut. The
  tool makes small designs with derived, gated and multiplexed clocks, latches, memories and resets, cuts them
  at random, invents when its signals change, and compares outputs, exchanged values and registers with
  monolithic Verilator in every mode of the gate, whose every eval is checked as well (`HDLPDES_GATECHECK`).
  `--with open` adds units of latches that anything can open, `--with free` dividers that no reset stops,
  `--with srst` registers with a synchronous reset, `--with nest` modules in modules (the tool's help names
  all of them). With `--auto`, `autosplit.py` makes the cut.

## Cross-partition messaging

This section describes an ungated Earl Grey split, `ot_eg_cry3e0`, as a concrete example.

**Channels.**
- Boundary bits are grouped into channels keyed by (sender, receiver, phase): 20 channels and
  15,434 bits for cry3e0.
- Clock-carrying ports get channels of their own.
- A cut is rejected only when dependencies form a cycle within one phase.

**Transport.**
- Within a process, each channel is a lock-free single-producer, single-consumer ring of 64 slots (more
  if the receiver's clock is so slow that it looks only now and then), with the producer and consumer
  counters on separate cache lines.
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
  that phase's outputs. A gated partition evaluates only what those outputs need (phased evaluation, above).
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

### Automatic partitioning

`tools/autosplit.py` got a design, a workload and the number of cores, and the same options for all of them.
[docs/PARTITIONING.md](docs/PARTITIONING.md) has the measured rates of every design, also those of the
hand-made splits, of METIS on the same units, and of the same logic undivided on one core. It describes how
the tool works, how well it predicts a split's speed, what it brought to light, and what did not help.

What it finds, without being told: Earl Grey's CPU core and its lockstep shadow in partitions of their own, as
in the hand-made split; one or two Rocket tiles and one OpenPiton tile per partition; and in `systolic16`, one
flat module, bands of rows, narrower where a band has two neighbours.

**Held-out designs.** The C910, the C906, OpenPiton, VeeR EH1 and the Vortex GPU were added after the method
was fixed: no option was chosen for them. They did show gaps, which were closed for all designs: a clock gate
that is not a module of its own (OpenPiton), combinational loops behind the inputs, which Verilator settles by
repeating logic (OpenPiton and the C910), an output that a constant drives as well, a clock multiplexer in the
module of its divider, values that are sent several times in a time step, and a table whose selection logic
every piece of it copied (C910), more memory than the machine has (OpenPiton), messages at falling edges that
change nothing (EH1), and a gate that made one function of all busy logic and a netlist that made thousands of
one-bit wires of a few wide shifts (Vortex).

**Blind test.** With the tools finished, the XuanTie E906 and BlackParrot (four tiles) went through them, once
each. On four cores they run 1.5 times and 6.7 times as fast as the best Verilator.

**What it costs.** A flow took 2 to 43 minutes for the synthetic designs, Rocket and the single cores, 1.7 to
3.6 hours for BlackParrot, OpenPiton and Earl Grey, and 6.1 hours for the C910, most of it in the compilers.
The largest process needed 8.3 GB (OpenPiton).

The rest of this section is the record of the hand-made splits, with the gate as it was then: whole functions
of Verilator's, skipped or not. The automatic splits are in the table at the top, and the hand-made ones,
built again with the tools of today, in [docs/PARTITIONING.md](docs/PARTITIONING.md#results).

### OpenTitan Earl Grey

Earl Grey is built at release `Earlgrey-PROD-M6` from OpenTitan's Verilator chip top
(`tools/gen_ot.py`). The workloads are our own ROM programs (`designs/ot/sw/wl/`), swapped without
a rebuild (`tools/ot_workload.py`).

**Against current Verilator (December 2026).** Verilator master was built from source (3dd6e3d,
5.055-devel), as was the latest release, 5.054. Both match 5.032 cycle for cycle on Earl Grey. The
best Verilator configuration is master on 4 threads with `threads_group` hints for the large IP
blocks (OTBN, AES, KMAC, HMAC, Ibex, CSRNG, entropy source, EDNs, keymgr, OTP, alert handler, LC,
flash control). It reaches 16.4–17.5k cycles/s. On one thread master runs 6.0k, 3 threads 12.4k,
4 threads without hints 15.4k, with a thread profile (PGO) 16.6k, and pinned to cry3e0's grouping
13.3k. Verilator 5.032 4T ran 4.7–6.1k.

Each configuration ran for 150k and for 1M cycles, 3 times each, rotating the order, with one
exclusive lease per workload. The steady-state rate is 850k / (median time for 1M − median time for
150k), cycles 150k–1M, by which point every workload is in its main loop (`crypto` finishes setup at
54k cycles, the first `base` iteration ends at 145k). Spreads were 0.3–3.9%.

| workload | what runs | best Verilator, steady | Verilator 5.054 4T | split, ungated (cry3e0, 1 + 1 + 2 threads) | split, cry3n, all gated | **split, cry3n, CPU partition ungated** |
|---|---|---|---|---|---|---|
| `crypto` | AES, KMAC, HMAC, CSRNG, OTBN every iteration | 16.6k cycles/s | 0.78× | 0.98× | 1.32× | **1.51×** |
| `periph` | fast UART with RX, GPIO, peripheral-crossbar reads | 16.4k | 0.79× | 0.97× | 1.36× | **1.38×** |
| `cpu` | SRAM sorting only | 16.6k | 0.78× | 0.97× | 1.34× | **1.52×** |
| `idle` | WFI with timer wakeups | 17.5k | 0.76× | 1.09× | **5.54×** | 2.21× |
| `base` | boot, sort, SHA-256, timer, GPIO, UART | 16.6k | 0.78× | 0.96× | 1.32× | **1.42×** |

All splits are compiled with Verilator master and run on 3 threads (the ungated one on 4 cores).
The last column comes from a second session with Verilator measured again (16.6–17.6k); all-gated
cry3n gave 1.31–1.34× and 5.56× there. Over the first 150k cycles the all-gated split is
1.42–1.47× (`idle` 3.16×). cry3n is exact against monolithic Verilator over 1M cycles on all five
workloads, both all gated and with the CPU partition ungated. On one core it runs `base` at 12.7k cycles/s, 2.11× Verilator master's single thread
(6.0k).

How the gated split was found (the cry3e0 rows and `cry3m` were screened over cycles 150k–400k with 2
runs each, the `cry3n` rows are the 150k–1M results above):

| step (`base`, steady, vs best Verilator) | |
|---|---|
| cry3e0 gated, compiled with 5.032 (the earlier best) | 0.53× |
| cry3e0 compiled with master, ungated (1 + 1 + 2 Verilator threads) | 0.93–0.99× |
| cry3e0 compiled with master, gated | 0.80× |
| `cry3m`: flash control and the I/O peripherals moved from the CPU partition to the gated crypto partitions | 1.21× |
| `cry3n`: also the PLIC, debug module, always-on timer, sensor control and retention SRAM | 1.32× |
| cry3n with the CPU partition ungated (`HDLPDES_NBAGATE=1,1,0`) | **1.42×** |

With master, gating cry3e0 cut the crypto partitions from 131k and 115k TSC per cycle to 12k and
17k, so they idled half the time while the CPU partition (204k gated, 185k ungated on 2 threads)
set the pace. Moving quiet blocks into the gated partitions fixes that balance. In cry3n the CPU
partition (Ibex, crossbars, memories, clock, reset and power managers) is still the busiest: 121k
TSC per cycle gated, 115k ungated, against 14k and 50k for the other two.

**Splitting the CPU from the bus (`x4cp`).** Steady state, cycles 150k–400k, median of 3 runs of each
split with its own best gating. The Verilator column is master with 4 threads and `threads_group`,
measured the same day:

| workload | best Verilator | cry3n, 3 partitions | **x4cp, 4 partitions** | x4cp vs Verilator | x4cp vs cry3n |
|---|---|---|---|---|---|
| `base` | 17.0k cycles/s | 23.8k | **40.8k** | **2.40×** | 1.72× |
| `cpu` | 16.6k | 25.5k | **44.8k** | **2.69×** | 1.76× |
| `crypto` | 16.4k | 25.1k | **31.1k** | **1.89×** | 1.24× |
| `periph` | 16.8k | 22.9k | **39.8k** | **2.37×** | 1.74× |
| `idle` | 17.4k | **96.7k** | 91.5k | 5.25× | 0.95× |

x4cp matches monolithic Verilator over 400k cycles on all five workloads, on the output pins and on
the final register values. (`gsplit.py xcheck` compares the output pins. The registers were compared
by an experiment script that is not in this repository.) The one exception is the JTAG instruction
registers of the debug module and the life-cycle controller. Their reset is active from time 0 and
their clock never runs, so a partition's model never sees a reset edge. This holds for every split; the
workloads do not use JTAG.

**History: against Verilator 5.032.** All results in the rest of this section were measured against
Verilator 5.032, the Debian package. Runs were 400k cycles each, median of 3, against Verilator 4T,
which was the best 5.032 configuration on every workload (1T 2.2–2.5k, 2T 3.3–3.9k, 4T 4.6–5.9k
cycles/s; cry3e0 runs 5.1k on `crypto` to 6.4k on `idle`):

| workload | what runs | cry3c, ico ungated | cry3c, ico gated | **cry3e0, gated** |
|---|---|---|---|---|
| `crypto` | AES, KMAC, HMAC, CSRNG, OTBN every iteration | 1.017× | 1.054× | **1.092×** |
| `periph` | fast UART with RX, GPIO, peripheral-crossbar reads | 0.987× | 1.045× | **1.066×** |
| `cpu` | SRAM sorting only | 1.005× | 1.051× | **1.099×** |
| `idle` | WFI with timer wakeups | 0.971× | 1.092× | **1.095×** |
| `base` | boot, sort, SHA-256, timer, GPIO, UART | 0.995× | 1.046× | **1.092×** |

The ungated column comes from a separate session from the two gated columns.

Earl Grey took several steps to reach parity with Verilator 5.032 and then a win. Each row is a
different split or runtime change:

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

**Change-gated functions against 5.032** (`HDLPDES_NBAGATE`, `tools/nbagate.py`). The gated split is cry3e0 with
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
(`tools/gen_rocket.py`). They are partitioned at module instances; the best hand-made split of `rocket_s4` is
`designs/specs/rocket_s4_008.json`.

**Against current Verilator.** Steady state, cycles 300k–1.5M, 3 runs each, in exclusive leases on
two consecutive days (the 5.032 and plain-master rows are from the first):

| configuration | cycles/s | vs best Verilator |
|---|---|---|
| Verilator 5.032, 4 threads | 80.2k | 0.47× |
| Verilator 5.054, 4 threads | 153.6k | 0.91× |
| Verilator master, 4 threads | 143.5k | 0.85× |
| **Verilator master, 4 threads, `threads_group` on `RocketTile`** | **169.1k** | **1.00×** |
| split s4_008, compiled with 5.032, 4 threads | 142.8k | 0.84× |
| split s4_008, compiled with master, 4 threads | 137.5k | 0.81× |

Profiled with master, the two partitions that hold two tiles, or a tile and the L2, take 3.7–3.8G TSC per 200k
cycles each, the other two 1.2G and 2.3G. With four tiles and the L2 on four cores one partition always holds
two of them. From these costs, 4-way splits that keep each tile and the L2 whole should end near 0.85×; splits
that cut a tile open have not been measured with master. Gating whole functions makes the master-compiled
split 1.6× slower: 1–9% of the function runs change nothing. (With functions cut by activity it is the other
way round, see the table at the top.)

**History: against Verilator 5.032.** All runs used 4 threads and every one was exact:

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

Gating whole functions does not pay on Rocket. Each partition runs 2–4 large generated functions per
cycle that nearly always change something. Saving and comparing their outputs (up to 10 KB per run)
costs more than skipping saves, so the profile keeps all four partitions ungated. Gated everywhere,
150k cycles on 4 threads take 1.62 s against 1.03 s.

### Synthetic multi-die and multi-clock designs

Against current Verilator, in cycles/s. Each split and its own Verilator ran in one exclusive
lease; the 5.032 and master sessions were run on the same day:

| design | Verilator 5.032, 1 / 2 / 4 threads | Verilator master, 1 / 2 / 4 threads | split compiled with 5.032 / master, 4 threads | split vs best Verilator |
|---|---|---|---|---|
| `clksoc_c8` | 89.7k / **98.7k** / 81.7k | 71.3k / 80.3k / 83.4k | **176.3k** / 125.9k | **1.79×** |
| `mdsoc_4x2` (METIS) | 214k / **245k** / 171k | 171k / 153k / 144k | **1.10M** / 802k | **4.47×** |
| `systolic16` (row bands) | 448k / 693k / 731k | 1.27M / **1.35M** / 1.21M | **1.75M** / 1.56M | **1.29×** |

Every split matched monolithic Verilator. Master is slower than 5.032 on the two designs built from
picorv32 cores, both monolithic and partitioned.

History, against Verilator 5.032: runs used 4 threads, and speedups are over single-threaded
monolithic Verilator (`tools/gsplit_suite.sh`):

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

Prerequisites (Debian/Ubuntu): g++ ≥ 11, make, python3, Verilator 5.032 or master (3dd6e3d, built
from source; the post-processing passes are written for 5.050 and later but tested only there), yosys,
iverilog. Earl Grey also needs `riscv64-unknown-elf-gcc`;
`tools/gen_ot.py` fetches OpenTitan, fusesoc (in a venv) and sv2v.

```sh
sudo apt-get install -y g++ make python3 python3-numpy yosys iverilog verilator metis
make && make designs && make test       # interpreted kernels and their correctness sweep
```

**Run a split and check it against Verilator:**

```sh
python3 tools/gsplit.py info   mdsoc_2x2 partan:hier:4          # partitions, channels, phases
python3 tools/gsplit.py xcheck mdsoc_2x2 partan:hier:4 2000 --threads 1,4
python3 tools/gsplit.py bench  systolic16 'partan:band:row\[(\d+)\]:4' --threads 1,2,4
python3 tools/speed.py systolic16 200000 mono:1 mono:4 build/gsplit/systolic16/*/Vsplit   # simulators that are already built, in turns
python3 tools/test.py --split                                   # regression list (--gated, --auto, --random: see there)
python3 tools/test.py --split --gated --only 'clksoc|clkgate'   # some of its cases
python3 tools/fuzz.py 1:20                                      # random designs, cut at random
```

The first of these commands for a split analyses and builds it, which for a chip takes one core for minutes. From then on `xcheck`, `bench`
and `profile` start at once, until the design, the spec file, an option or one of the tools changes. So before a run that needs several
cores or a quiet machine, let `xcheck ... 100 --threads 1` build the split.

**Partition a design automatically** (all of it: units, trace, search, build, check, measurements; the
measurements need a quiet machine):

```sh
python3 tools/autosplit.py run mdsoc_4x2 --window 10000:210000            # result: build/auto/mdsoc_4x2/best.json
HDLPDES_NBAGATE=1 python3 tools/gsplit.py bench mdsoc_4x2 inst:build/auto/mdsoc_4x2/best.json --threads 4
python3 tools/autosplit.py calibrate                                      # machine constants, once some splits are measured
# several workloads, for a machine with 4 free cores; the steps can also be run one by one (units, build, trace, ...)
python3 tools/autosplit.py run ot_eg --parts 4 --window 150000:400000 --names base,cpu,crypto,periph,idle \
    --prepare "python3 tools/ot_workload.py use {}"
```

`--window` is the part of the run that counts: choose it after reset and boot. A split suits the programs that
were traced, and can lose up to a third of its lead with others
([docs/PARTITIONING.md](docs/PARTITIONING.md#another-program)), so name all that matter with `--names`.

The recorded run also tells what other computers would bring, without running anything there. `--parts`
decides how small the units are, so record again for many more cores:

```sh
python3 tools/autosplit.py scale mdsoc_4x2 --shapes 1x8,2x4 --link 10 --sizes 1,16     # machines x cores, µs between them, times the work
python3 tools/autosplit.py run clksoc_c8 --parts 16 --rounds 0 --window 10000:410000   # units for 16 cores and their record, nothing else
python3 tools/autosplit.py scale clksoc_c8 --shapes 4x4 --link 100 --sizes 20000 --dies die0,die1,die2,die3   # a die per server
```

**Your own design** needs a top module that can be synthesized (memories with their program inside, no
test bench) and a file `designs/defs/TOP.json`, named after that module:

```json
{"sources": ["rtl/mychip.v", "rtl/rest.v"], "clocks": ["clk"], "reset": ["rst_n", 0]}
```

The first source holds the top module; `reset` names the reset input and its active value. All other inputs
get random values every cycle, and the outputs are what the exactness check compares, so give the top module
outputs that show whether it works (a signature of the retired instructions, the console).
`tools/gen_rtlmeter.py` makes such top modules for seven published designs. Then:
`python3 tools/autosplit.py run mychip --window A:B`.

**The splits of the results table** come with the change rates that the gate groups functions by, so nothing
has to be searched or traced again. The large designs have to be fetched first (below, or
`tools/gen_rtlmeter.py`):

```sh
export HDLPDES_VERILATOR=~/opt/verilator-master/bin/verilator HDLPDES_NBAGATE=1
python3 tools/gsplit.py xcheck systolic16 inst:designs/specs/auto/systolic16.json 2010000 --threads 4 --state
python3 tools/speed.py systolic16 10000:2010000 --build mono:1 mono:2 mono:4      # before the machine is yours alone
python3 tools/speed.py systolic16 10000:2010000 mono:1 mono:2 mono:4 build/gsplit/systolic16/systolic16_inst_v5055_gated
```

**Rocket Chip:**

```sh
designs/third_party/rocket/fetch.sh && python3 tools/gen_rocket.py     # for rocket_s8 also: fetch.sh small_8_1
python3 tools/gsplit.py xcheck  rocket_s4 inst:designs/specs/rocket_s4_008.json 30000 --threads 1,4
python3 tools/gsplit.py bench   rocket_s4 inst:designs/specs/rocket_s4_008.json --threads 4
python3 tools/gsplit.py profile rocket_s4 inst:designs/specs/rocket_s4_008.json 20000 --threads 4
tools/costs.py rocket_s4 --cost vprof          # instance costs: static | vprof | fb
tools/ipart.py rocket_s4 --k 4 --algo vprof+2 --out p.json
```

**OpenTitan Earl Grey** (the first build takes about 10 minutes and 2 GB for monolithic Verilator; the
split analysis needs about 3 GB):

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
# the best hand-made split: x4cp, gated, compiled with another Verilator (built in ot_eg_x4cp_inst_v5055_gated)
export HDLPDES_VERILATOR=~/opt/verilator-master/bin/verilator
HDLPDES_NBAGATE=1 python3 tools/gsplit.py xcheck ot_eg inst:designs/specs/ot_eg_x4cp.json 400000 --threads 4
HDLPDES_NBAGATE=1,1,0,0 build/gsplit/ot_eg/ot_eg_x4cp_inst_v5055_gated/Vsplit 1000000 1 - 4 1   # gate p0, p1
```

`HDLPDES_VTHREADS=1,1,2` with 3 runtime threads needs 4 free cores: waiting threads spin. With fewer
CPUs than threads they take turns instead, which is good enough for `xcheck` and says nothing about
speed (`bench` and `profile` warn). `profile` with
`HDLPDES_NBAGATE` set runs gated and ungated and saves the faster choice per partition, which
`HDLPDES_NBAGATE=auto` then uses.

## Runtime options

Most options are environment variables, read when the split is generated or when it runs.

| variable | effect |
|---|---|
| `HDLPDES_VERILATOR=path` | the `verilator` executable to compile with (build time; default the one on the path). Builds go in directories of their own, suffix `_v<version>` |
| `HDLPDES_VTHREADS=a,b,…` | Verilator threads per partition (build time) |
| `HDLPDES_ICOGATE=0` | disable change-gated ico (on by default with 5.032, off with 5.050 and later) |
| `HDLPDES_NBAGATE=1` (or `a,b,…`, `auto`) | change-gated functions. At build time: a separate `_gated` build whose single-threaded partitions get both evaluation paths. At run time, for all partitions or per partition: 0 off, 1 adaptive, 2 and 3 every function ungated or gated, 4 adaptive without Verilator's own code, 5 a test that changes mode every few evals; `auto` is the choice `profile` saved |
| `HDLPDES_EXACT_RESETS=1` | build time: asynchronous resets between partitions are signals like any other, as with `"exact_resets": true` in the spec. Builds go in directories of their own, suffix `_xrst` |
| `HDLPDES_FNSTAT=file` | gated builds: every partition writes `file.<p>`, the runs and the time of each function |
| `HDLPDES_EVALS=1`, `2` | monolithic Verilator: evaluate a falling clock edge and the data inputs that change with it together or one after the other. Default: together, if the model is triggered by rising edges of input clocks only |
| `HDLPDES_PROF=1` | per-partition eval cost, evals per cycle, idle time, per-channel message and change counts |
| `HDLPDES_WARM=N` | time and profile only what comes after the first N cycles (steady state) |
| `HDLPDES_SUM=1` | print a checksum of everything that each partition publishes, to compare two runs without recording outputs |
| `HDLPDES_MAP=a,b,…` | which thread steps which partition (default: round-robin) |
| `HDLPDES_RING=N` | slots per channel (default 64; 1024 with declared lookahead or optimism) |
| `HDLPDES_STALL=N` | after N seconds in which no partition gets on (default 60), the run says who waits for whom and ends with exit code 4 |
| `HDLPDES_JOBS=N` | build time: partitions compiled side by side |
| `HDLPDES_VERBOSE=1` | build time: progress of the analysis on stderr |
| `HDLPDES_PROCS=a,b,…` | map partitions to processes connected over TCP |
| `HDLPDES_CPUS=N` | other programs run beside this one, only N CPUs are left for it: `gsplit.py` compiles with N processes. A run with more threads than that (or than the CPUs it is bound to) lets waiting threads give up their CPU instead of spinning |
| `HDLPDES_OPT=1` (`_OPT_D`, `_OPT_MAXSTATE`) | optimistic execution with checkpoint and rollback |
| `HDLPDES_DEFER=1` | apply rising-edge-only inputs just before the next rising edge |
| `HDLPDES_PRUNE_LOOPBACKS=1` | drop loopbacks that no same-step sampler needs (kept by default) |
| `HDLPDES_FULL_NEED=1` | wait for every lower phase instead of need sets |
| `HDLPDES_CKPT_TEST=N` | save, run ahead and restore every N cycles (rollback test) |
| `HDLPDES_GATECHECK=1` | build time, with `HDLPDES_NBAGATE`: after every gated eval, compare all variables of the design with what Verilator's own code makes of the same moment, and stop at the first difference (very slow; directories of their own, suffix `_check`) |
| `HDLPDES_DEFS=dir`, `HDLPDES_CFLAGS=flags` | another directory with `TOP.json` files of designs; other flags than `-O2 -march=native` for every compiled model, for tests on small designs |
| `HDLPDES_SEED_FROM=dir`, `HDLPDES_NO_SEED=1` | a build starts from what the analysis of a related split of the same design has found (port splits, expansions), which it looks for itself; name another build, or switch that off |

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
| `systolic8`, `systolic16` | `designs/rtl` | output-stationary systolic MAC arrays, one flat module |
| `mesh16` | `designs/rtl` | `systolic16` with every processing element an instance: 256 equal small instances |
| `regbank` | `designs/rtl` | register banks behind address decoders, for the regression: the one-hot tables of Verilator 5.050 and later |
| `clkgate` | `designs/rtl` | four small tiles behind clock gates that have a synchronizer inside, for the regression |
| `loops` | `designs/rtl` | a chain of tiles whose buses depend on other bits of themselves, for the regression: logic that Verilator settles in a loop |
| `twodrv` | `designs/rtl` | two blocks joined by nets with a constant as a second driver, for the regression |
| `clkmux`, `latein`, `softrst` | `designs/rtl` | for the regression: a value sampled between two of its changes in one time step, data inputs that change after a sampling clock edge, a reset in mid-run |
| `negclk`, `latches`, `idle` | `designs/rtl` | for the regression: a clock that one module inverts and another one uses, latches that are open when their data changes, partitions that hardly ever look at their inputs |
| `corner` | `designs/rtl` | for the regression: registers with a start value and no reset, a derived clock that is high from the start, a three-state bus with drivers in two blocks, an output that is an input, an undriven one, memories with contents and with 301 write ports |
| `c910` | XuanTie C910 from RTLMeter (fetched) + `tools/gen_rtlmeter.py` | two out-of-order RV64GC cores, L2, PLIC, AXI, memory; one core runs CoreMark. Held out: added after the method was fixed, no option was chosen for it |
| `c906` | XuanTie C906, likewise | one in-order RV64GCV core with caches, PLIC, AXI, memory, running CoreMark. Held out as well |
| `piton4` | OpenPiton with Ariane (CVA6) cores, likewise | mesh of 2×2 tiles: an RV64GC core, private caches, a slice of the shared L2 and three routers in each; memory and I/O in a second clock domain behind asynchronous FIFOs; all four cores run Dhrystone. Held out as well |
| `eh1`, `eh1_asic` | VeeR EH1, likewise | dual-issue in-order RV32IMC core with instruction cache, closely coupled memories, interrupt controller and AXI ports, running CoreMark; registers with enables, or with a clock gate per register group. Held out as well |
| `vortex1`, `vortex4` | Vortex, likewise | GPU for RISC-V programs: one or four cores with 4 warps of 4 threads, floating-point lanes, local memory and caches, multiplying two matrices. Held out as well |
| `e906` | XuanTie E906, likewise | small in-order RV32 core with floating-point unit, caches, interrupt controller, AHB interconnect and peripherals, running CoreMark. Blind: the tools were finished before it was first tried |
| `bp4` | BlackParrot, likewise | 2×2 tiles: an in-order RV64GC core, coherent caches and a slice of the L2 cache in each, on mesh networks. One core runs Dhrystone, the others wait. Blind as well |
| `mac4`, `fir16`, `crc_bank` | `designs/rtl` | arithmetic lanes, FIR tap chain, 32 independent CRC engines |
| `s9234` … `s38584` | ISCAS'89 | classic parallel logic-simulation benchmarks (interpreted kernels only) |

Third-party sources and licenses are listed in [designs/third_party/README.md](designs/third_party/README.md).
OpenTitan, Rocket, the C910, the C906, the E906, OpenPiton, VeeR EH1, Vortex and BlackParrot are fetched by
script and are not stored in this repository.

## License

The code and documentation of this project are under the [MIT License](LICENSE). Third-party designs, whether stored in
`designs/third_party/` or fetched by script, keep their own licenses.

## Repository layout

```
src/              C++20 interpreted simulator: netlist, models, sequential and Time Warp kernels, partitioners, CLI
tools/gsplit.py   partition analysis, per-partition Verilog, runtime generator, xcheck / bench / profile / predict
tools/autosplit.py, autosplit.cpp   automatic partitioning: units, trace, search on replays, build, measure, calibrate
tools/icogate.py  change-gated ico rewrite of Verilator's generated C++
tools/nbagate.py  change-gated logic functions: rewrite of Verilator's generated C++
tools/regroup.py  cuts Verilator's functions by activity and instance, for nbagate.py
tools/rtlil.py    writes netlists in Yosys' text format, which takes Yosys a fraction of the memory that JSON does
tools/cut.py      cuts a flat netlist into one module per partition, with ports for the bits that others read
tools/speed.py    the speed of built simulators side by side, from any cycle on, in as few runs as that takes
tools/statecheck.py   compares the registers and memories of a split with those of monolithic Verilator (xcheck --state)
tools/fuzz.py     random designs, cut at random or by autosplit.py, against monolithic Verilator
tools/            ipart.py, autopart.py, cdcmap.py, activity.py, costs.py, costmodel.py, costdata.py,
                  search.py, procmap.py (partitioning and cost models); gen_ot.py, ot_workload.py,
                  gen_rocket.py, gen_rtlmeter.py, gen_mdsoc.py, gen_clksoc.py (designs); verilator_ref.py (monolithic
                  reference); split_run.py (hand-built die split); bench.py, report.py, test.py, xcheck_*.py
designs/specs/    partition specs (instance → partition): the hand-made ones, and in auto/ those of
                  tools/autosplit.py with their change rates
designs/rtl/      benchmark RTL; designs/ot/sw/ Earl Grey ROM workloads
docs/             PARTITIONING.md (the automatic partitioner: results, how it works, what it brought to light),
                  ROADMAP.md (plan, the full record of results, open findings), OPTIMISM.md, RELATED_WORK.md,
                  DESIGN.md, NETLIST_FORMAT.md
build/, results/  generated (not tracked)
experiments/      prototypes outside the tool: time_warp (prediction between machines, docs/OPTIMISM.md),
                  many_machines (a model of it for 4 to 64 servers, fed with traffic between real cores),
                  rollback_cost (what saving and restoring state costs when a partition is large)
```
