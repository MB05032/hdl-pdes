# Automatic partitioning

`tools/autosplit.py` takes a design, a workload and a number of cores, and returns a split. Until then every good
split in this repository came from knowing the design: which blocks are quiet, where the CPU ends and the bus
begins. This is the record of what the tool achieves, how it works, what had to change around it, and what did
not help. Work of 2026-12-21 to 2027-01-01.

## Results

Simulated cycles per second in steady state after boot, on four cores of an i5-3450. Everything about one design ran in turns in one
session on a quiet machine (`tools/speed.py`, windows as in the README). Every split was compared with Verilator over the whole
window: the outputs in every cycle, the registers and memories at the end. All of it was equal, except for one bit of Earl Grey's JTAG
logic ([Limits](#limits), "Constants across a cut").

| design | best Verilator | hand-made split | METIS, 4 cores | **automatic split, 4 cores** | vs best Verilator | one partition, 1 core | 4 cores vs 1 |
|---|---|---|---|---|---|---|---|
| OpenTitan Earl Grey, `base` | 16.9k (master, 4 threads, hints) | 96.2k | 103k / 112k | **125k** | **7.40×** | 51.0k | 2.46× |
| OpenTitan Earl Grey, `cpu` | 16.9k (master, 4 threads, hints) | 99.2k | 113k / 126k | **153k** | **9.02×** | 49.8k | 3.06× |
| OpenTitan Earl Grey, `crypto` | 16.9k (master, 4 threads, hints) | 75.6k | 80.7k / 85.5k | **103k** | **6.08×** | 41.2k | 2.49× |
| OpenTitan Earl Grey, `periph` | 16.9k (master, 4 threads, hints) | 104k | 103k / 111k | **118k** | **7.00×** | 55.8k | 2.12× |
| OpenTitan Earl Grey, `idle` | 17.5k (master, 4 threads, hints) | 300k | 202k / 233k | **224k** | **12.82×** | 258k | 0.87× |
| Rocket Chip, 4 cores | 172k (master, 4 threads, hints) | 166k | 310k / 307k | **307k** | **1.78×** | 89.3k | 3.44× |
| Rocket Chip, 8 cores | 107k (master, 4 threads, hints) | – | 158k / 159k | **157k** | **1.47×** | 34.6k | 4.53× |
| XuanTie C910, 2 cores² | 5.3k (master, 4 threads, hints) | – | – | **16.9k** | **3.21×** | 6.9k | 2.44× |
| XuanTie C906² | 55.9k (master, 4 threads) | – | 129k / 143k | **175k** | **3.13×** | 54.9k | 3.19× |
| OpenPiton, 4 tiles² | 25.2k (master, 4 threads, hints) | – | – | **48.5k** | **1.93×** | 12.7k | 3.81× |
| VeeR EH1² | 168k (master, 4 threads) | – | 203k / 223k | **252k** | **1.51×** | 101k | 2.49× |
| Vortex GPU² | 153k (master, 4 threads) | – | 325k / 311k | **339k** | **2.21×** | 157k | 2.16× |
| XuanTie E906³ | 123k (master, 4 threads) | – | 144k / 167k | **188k** | **1.53×** | 74.3k | 2.54× |
| BlackParrot, 4 tiles³ | 21.5k (master, 4 threads, hints) | – | 91.5k / 138k | **144k** | **6.71×** | 34.4k | 4.19× |
| `clksoc_c8`, 4 dies, 32 cores | 100k (5.032, 2 threads) | 185k | 193k / 245k | **268k** | **2.68×** | 95.3k | 2.81× |
| `mdsoc_4x2`, 4 dies, 8 cores | 285k (5.032, 2 threads) | 1.47M | 1.38M / 1.39M | **1.45M** | **5.09×** | 254k | 5.71× |
| `picorv32_mc4`, 4 cores | 688k (5.032, 1 thread) | 2.67M | 2.57M / 2.61M | **2.69M** | **3.91×** | 693k | 3.88× |
| `systolic16` | 1.64M (master, 2 threads) | 3.06M | 3.03M / 2.84M | **2.97M** | **1.82×** | 1.64M | 1.82× |
| `mesh16` | 1.67M (master, 2 threads) | – | 2.31M / 2.70M | **3.43M** | **2.06×** | 1.75M | 1.96× |

- **Best Verilator** is the fastest configuration tried, named in brackets. Tried were, for the synthetic designs, 5.032 and master
  (5.055-devel, 3dd6e3d) with 1, 2 and 4 threads. For the SoCs and cores: master with 1, 2 and 4 threads, and with 4 threads and
  `threads_group` hints that keep a core or a large block on one thread; 5.032 with 4 threads for Rocket and VeeR EH1 (it refuses the
  code of Vortex and the C906); 5.054 with 4 threads for Earl Grey and Rocket.
- **One partition** is the same logic with the same change rates and the same gate, not divided, on one core. The last column is therefore
  what the division alone brings.
- **METIS** divides the same units with the same measured costs by the usual objective, the least communication at equal load. The first
  number is its split with default options, the second the best of 120 splits by replay
  ([Against a graph partitioner](#against-a-graph-partitioner)).
- **Hand-made** splits are the best ones of this repository before. They were built with the tools of this branch, and the number is the
  best of several variants: with and without the gate, with functions grouped by the change rates of the automatic flow, and with the
  registers between the units where the tools put them now.
- ² Held out: added after the method was fixed, and no option was chosen for them. They still shaped the tools: all of them showed gaps,
  which were closed for every design (below), and the constants of the function grouping were picked by timing seven designs, EH1, the
  C906 and Vortex among them.
- ³ Blind: tried only after the tools were finished ([A blind test](#a-blind-test)).

**In short:**

- The automatic split beats the best Verilator on all fifteen designs, by 1.5 to 12.8 times, 2.7 times in the geometric mean (Earl Grey
  counted once).
- Two effects multiply. One partition on one core, which only skips more work, runs 1.0 to 9.1 times as fast as Verilator with one thread
  (mean 2.1). Four partitions on four cores run another 1.8 to 5.7 times as fast (mean 3.0). Verilator's own threads give
  1.0 to 4.0 times (mean 2.3).
- Earl Grey's `idle` is the exception. The chip sleeps, one partition on one core is 38.5 times as fast as Verilator with one thread, and
  the split on four cores is slower than that one (0.87 times its speed). Nearly all that still runs is in one of the four partitions, the
  one with the clock, reset and power managers and the peripherals. Its evals take 11,000 clock ticks per cycle, those of the single
  partition 11,400, so there is nothing to divide, and the messages come on top. The search minimizes the mean over the five programs, and
  there the sleeping chip counts for 12% of the time.
- Earl Grey's programs go on after cycle 400,000. Over cycles 150k to 1M the split runs 7.39, 9.02, 6.12, 6.94 and 12.67 times as fast as
  the best Verilator (in the order of the table), within 1% of the ratios there, and it is equal to Verilator up to the last of these
  cycles.
- More than four times on four cores is possible because every core brings its own caches ([below](#other-computers)). A design with tens
  of GB per server would not get that part.
- The hand-made splits are equalled where a design falls apart into equal pieces (0.97 to 1.01 times their speed), and beaten on
  `clksoc_c8` (1.45), Rocket (1.85) and Earl Grey (1.18 in the mean of its programs, 0.75 on `idle`).

### A blind test

With the tools finished (commit `b506b6e`), two more designs went through them, once each, with the default options: the XuanTie E906,
a small in-order core with its peripherals, and BlackParrot with four tiles of a core, coherent caches and mesh networks. Nothing was
changed for them. (Random designs led to a few more fixes later. They leave every partition of both designs as it was.) 

The E906 was done after half an hour. The first round already held the best of its six splits, although the replay had expected it to take
37% longer than it did. BlackParrot took 1.7 hours. One of its four cores runs Dhrystone and the others wait, so the tool had to find
parallelism inside a single core, as in the C906. The best of its eight splits came from the third round and is 9% faster than the best of
the first. On four cores, the splits run 1.5 times and 6.7 times as fast as the best Verilator, and 2.5 times and 4.2 times as fast as the
same logic with the same gate on one core.

Two reservations. The first attempt with BlackParrot ended in Yosys, before the tools had seen the design, because of a mistake in our
conversion. And both designs come from the collection that supplied most of the held-out ones
([RTLMeter](https://github.com/verilator/rtlmeter)): processor cores with caches and buses, like nearly everything here. What the tool
does with other kinds of hardware, this test does not say.

What had to be done by hand comes before the tools. Both designs need a test bench that can be synthesized, with memory and program
inside (`tools/gen_rtlmeter.py`). BlackParrot also has to be converted, because Yosys does not read its SystemVerilog, and the
converter, sv2v 0.0.13, gets four things in it wrong: the size of a parameter without a type, `'1` inside a conditional, arrays numbered
by direction, and `inside` with wildcards, which only a simulator with four states then evaluates as meant. The tools would have
simulated the wrong design just as faithfully. A comparison of all signals with the original sources found the errors.

### Another program

A split is made for the program in its trace. The shipped splits of five designs also ran programs that they had never seen, against
Verilator by turns as above, and were again compared with it over the whole window.

| Design | Program it was not made for | Best Verilator | Shipped split | Split against Verilator | the same with its own program | Split against one partition | the same with its own program |
|---|---|---|---|---|---|---|---|
| VeeR EH1 | CoreMark, code in the core's own memory | 166,204 | 231,420 | 1.39× | 1.51× | 2.11× | 2.49× |
| VeeR EH1 | Dhrystone | 165,605 | 187,070 | 1.13× | 1.51× | 2.77× | 2.49× |
| C906 | `memcpy` | 56,219 | 119,399 | 2.12× | 3.13× | 3.24× | 3.19× |
| C910 | `memcpy` | 4,907 | 13,497 | 2.75× | 3.21× | 2.41× | 2.44× |
| E906 | `memcpy` | 122,973 | 185,303 | 1.51× | 1.53× | 2.73× | 2.54× |
| OpenPiton | a token passed between the cores | 25,752 | 60,690 | 2.36× | 1.93× | 4.00× | 3.81× |

All these runs were exact. With five of the six programs the lead over Verilator is smaller than with the program of the trace, by 1%
(E906) to 32% (C906). OpenPiton's grows, because the program leaves more to skip: one partition alone runs 19% faster with it.

**What does not fit any more?** Two things in a split come from the trace: which units lie together, and the change rates by which the
functions are grouped. For two designs the flow also made a split from the trace of the other program. Then the two were crossed: the
units placed for one program, the functions grouped for the other. Speed, with the split made for the running program as 1:

| Design | Program running | Split made for it | placement of the other program | change rates of the other program | both |
|---|---|---|---|---|---|
| VeeR EH1 | CoreMark | 240,572 | 0.97 | 0.88 | 0.80 |
| VeeR EH1 | Dhrystone | 245,610 | 0.78 | 0.83 | 0.75 |
| C906 | CoreMark | 172,224 | 0.94 | 0.93 | 0.89 |
| C906 | `memcpy` | 158,690 | 0.94 | 0.84 | 0.76 |

Both parts matter. Starting from the split made for the other program, new change rates alone bring 4% to 24%, a new placement alone 5% to
11%, and both together 13% to 33%. So a new program is worth a new trace, and mostly a new search as well. New change rates cost one trace
and one compilation.

**Several programs.** `--names` traces several programs, and then the mean over them counts, for the placement as well as for the groups
of functions. Earl Grey's split was made for its five programs in this way. On the two designs above:

| Design | Program running | Best Verilator | Split made for CoreMark | for the other program | for both |
|---|---|---|---|---|---|
| C906 | CoreMark | 57,015 | 174,188 (3.06×) | 149,697 (2.63×) | 167,805 (2.94×) |
| C906 | `memcpy` | 58,239 | 120,780 (2.07×) | 157,685 (2.71×) | 148,532 (2.55×) |
| VeeR EH1 | CoreMark | 167,165 | 253,177 (1.51×) | 194,480 (1.16×) | 239,345 (1.43×) |
| VeeR EH1 | Dhrystone | 166,201 | 184,384 (1.11×) | 247,091 (1.49×) | 237,433 (1.43×) |

The split for both programs is 4% to 6% behind the one made for the program that runs, and has the best mean of the three. On the C906
that took a second round of the search. After the first, the best split for both was 14% to 20% behind. The old placement would have done
there as well: with the change rates of both programs in place of its own, and nothing else changed, the shipped split of the C906 runs at
97% (CoreMark) and 98% (`memcpy`) of the special ones, 4% faster in the mean than the split that the search found for both.

### One long run or many short ones

Regressions run many independent tests. Four cores can then also simulate four copies of a design at once, each in one partition with the
gate, and need no split at all. Cycles per second on five designs, all four copies together, everything compiled with master and run by
turns:

| Design | The split on four cores | Four copies of one partition, together | against the split | against one copy alone | Four copies of Verilator, together | Verilator, 4 threads |
|---|---|---|---|---|---|---|
| Earl Grey, `base` | 125k | 192k | 1.54 | 3.77 | 22.8k | 17.0k |
| Rocket, 8 cores | 155k | 130k | 0.83 | 3.76 | 99.3k | 104k |
| BlackParrot | 141k | 130k | 0.92 | 3.76 | 27.0k | 21.6k |
| `mdsoc_4x2` | 1.12M | 946k | 0.84 | 3.78 | 685k | 158k |
| C910 | 17.4k | 26.0k | 1.50 | 3.75 | 5.9k | 5.6k |

- **The copies** lose about 6% each, because they share the last cache and the memory.
- **On Earl Grey and the C910** they simulate 1.5 times as many cycles per second as the split. Its partitions wait for each other in
  every cycle ([below](#where-the-time-goes)), and copies never wait.
- **On Rocket with eight cores, BlackParrot and `mdsoc_4x2`** the split is ahead even so (the copies reach 0.83 to 0.92 of it). Each of
  its partitions has the caches of a core to itself, and a copy of the whole design has to share them among all its parts.
- **Against Verilator** the split wins either way. It is 1.6 to 5.5 times as fast as four copies of Verilator with one thread together.

### What the search finds

Nobody told the tool what the blocks are. The units have names only for the reader of a spec.

- **Earl Grey.** The CPU core with its register file; its lockstep shadow core with the boot ROM; the main crossbar with the CPU's
  bus adapters, the main SRAM, the memories of the instruction cache, AES and HMAC; and everything else: all peripherals, the clock,
  reset and power managers, KMAC, OTBN, the entropy blocks, flash and OTP control and the alert handler, much logic with little to do.
  The hand-made split took the two CPU cores apart as well, after weeks of work.
- **Rocket.** With four tiles, a tile per partition and buses, memory and interrupt controller with one of them. With eight, two
  tiles per partition.
- **OpenPiton.** A tile per partition, although the units know nothing of tiles: a CVA6 core with its caches up to the L1.5, and with one
  of them the chipset and the memory. The routers and the L2 slice of one tile, which have next to nothing to do in this test, sit with
  another tile.
- **`mdsoc_4x2`**: a die per partition, and the links between them, which cost next to nothing, where there is room.
  **`picorv32_mc4`**: a core per partition.
- **`clksoc_c8`**, four dies of eight cores on clocks of different speed: six cores of the die on the main clock; its other two cores
  and half of the die on a switched clock; the die on half the main clock, with the clock manager; the die whose clock changes its
  speed, with the other half of the die on the switched clock. The hand-made split has a die per partition.
- **`systolic16`**, one flat module without instances: bands of 7, 2, 2 and 5 rows of the array. The two bands in the middle
  exchange messages with two neighbours and get fewer rows for that. The hand-made split has equal bands. **`mesh16`**, the same array
  with an instance per cell: bands of about 6, 4 and 6 rows on three cores. The fourth core stays idle, because one more band would cost
  more in messages than it saves.
- **C906**, one in-order core, across its pipeline: decoder, instruction buffer, branch predictor and debug triggers; the data path of
  the decoder with its write-back table, branch unit, multiplier, divider, retirement and control registers; the load-store unit with
  the integer registers and the vector unit; instruction cache, ALU, floating-point registers, MMU and bus unit with everything
  outside the core.
- **E906**, a smaller in-order core: decoder, floating-point unit, control registers, branch unit, divider and retirement; the load-store
  unit with the data cache and the branch target buffer; integer registers, instruction buffer and debug module; instruction cache,
  ALU, multiplier and interrupt controller with the buses and memories outside the core.
- **C910**, two out-of-order cores, of which the test uses one: the decoder, the renaming of the integer registers, their status table
  and register file, with the bus between the cores and the idle core; instruction fetch, the two integer issue queues and the
  second-level cache; the integer unit with the other issue queues and the vector registers; the reorder buffer, most of the
  load-store unit and the MMU.
- **BlackParrot**, four tiles, of which one runs the program. A tile per partition would leave three cores with next to nothing, and
  the tool spreads the busy core over all four partitions instead: data cache and front end; issue queue, hazard detection, write-back,
  control registers and divider; the floating-point pipes and the register files, with one of the idle tiles; the integer pipes with
  the other two.
- **VeeR EH1.** Aligner, branch predictor, instruction memory control, memories and bus bridge; decoder, register file, instruction
  buffer and debug module; trap logic, execution and triggers; the load-store unit with its bus buffer.
- **Vortex.** A lane of the floating-point unit in each partition. With them: instruction cache, scheduler and scoreboard; the four
  instruction buffers and the integer unit; operand collector, load-store unit and local memory; the data cache with memory arbiter and
  coalescer.

### Where the time goes

For nine designs, a run of 20,000 cycles in steady state recorded every eval and every message with its time. Following the chain of
evals and messages back from the end shows what decides how long a run takes. (The recording makes the runs up to 26% longer.)

| share of the time | logic at the rising edge | between the edges | at the falling edge | packing, polling, unpacking | messages on their way | changes of partition per cycle |
|---|---|---|---|---|---|---|
| OpenPiton | 95% | 0% | 1% | 3% | 1% | 0.4 |
| Rocket, 8 cores | 87% | 1% | 2% | 9% | 1% | 0.5 |
| C910 | 58% | 27% | 1% | 7% | 6% | 4.4 |
| Vortex | 51% | 5% | 18% | 23% | 3% | 0.4 |
| VeeR EH1 | 48% | 12% | 13% | 20% | 6% | 1.8 |
| C906 | 44% | 26% | 5% | 19% | 6% | 2.1 |
| BlackParrot | 41% | 31% | 16% | 10% | 3% | 1.4 |
| E906 | 34% | 31% | 0% | 33% | 1% | 0.2 |
| Earl Grey, `base` | 31% | 40% | 12% | 13% | 3% | 1.9 |

- **OpenPiton, Rocket and Vortex** wait for the work of their busiest partition. In Vortex a cycle takes only 9,100 clock ticks, so
  handling the messages adds nearly a quarter.
- **In the E906** one partition decides nearly everything. It has the longest evals at the clock edge and five steps between the edges,
  and spends a third of its time on about 36 messages per cycle, spread over 200 ports. The others wait for it.
- **In the C910, the C906 and Earl Grey** the chain runs from partition to partition, 4.4, 2.1 and 1.9 times per cycle. A better balance
  does not shorten such a chain. Only less logic on it does. In Earl Grey its two longest pieces are an eval on a derived clock in
  the partition with the clock manager and the peripherals (18% of the cycle), and the clock edge in the one with the CPU core (17%).
- **The runtime itself**, the two columns before the last, takes 4% to 34%. That is what designs of this size pay for their short cycles.
  When a server needs 0.1 s for a cycle, hardly anything of it should be left, because the messages grow far more slowly than the
  logic. The chain stays.

## How it works

A *unit* is the smallest piece of a design that the search moves. A *partition* is what one core runs.

1. **Units.** The instance tree is cut from the top down until no unit costs more than 6% of the design (for four cores, and less for
   more than four). An instance stays whole if a good part of its logic is its own, outside the instances in it, or would have to be
   copied for many of them. Hundreds of tiny siblings, and logic without instances, are cut as a graph: a node is what holds state,
   weighted by the logic it samples; an edge is the number of bits that one node reads of another. METIS bisects that graph
   recursively, so the pieces nest. Units that cannot run apart (a combinational cycle, a clock that is also used as data) are merged.
   This happens twice: by static cost first, then by the cost measured in a first trace.
2. **Trace.** Every unit becomes a partition of its own, all in one build, and the workload runs once. In sampled
   windows the run records each eval of each unit (functions that ran, boundary values that changed). It times
   every function with warm and with cold caches, and notes in which cycles each signal changes.
3. **Search.** `tools/autosplit.cpp` replays the conservative runtime on the trace, for any assignment of units to
   partitions: the ports that cross, their phases, what each partition evaluates when, what it waits for. Simulated
   annealing on these replays finds an assignment in minutes. Nothing is compiled.
4. **Check.** The best candidates are built, compared with monolithic Verilator in every cycle of the window, and
   timed. The time that each partition spends in evals corrects the costs of its units, and the search runs again: three
   times, and up to six times while every round makes the split at least 1% faster.
5. **Last step.** Two variants of the best split, which the replay cannot tell apart from it, are built and timed against it: with
   instances put together again whose units all lie in one partition, and without the change gate where it hardly pays.
   For the split it returns, the tool also compares the registers and memories at the end of the run.

The trace run is the hardest test of the runtime: with every unit a partition, a design is cut in every place at
once. It is compared with monolithic Verilator like any other split.

### How far to trust the replay

Every split that the flow builds is a test: the replay expected a time per cycle, and the run took one. 107 splits in 20 flows with the
final tools:

- **Before anything was measured** (the first round of each flow), the runs took typically 15% more or less than expected, at most
  43%. `mesh16` with Verilator 5.032 stands apart: its splits took four to five times as long. What a unit costs depends on
  what else is in the caches, and one factor for all designs is off by 19%.
- **After that**, when the measured splits correct the costs, the typical error is 9% (at most 38%, on Vortex). Most runs take longer than
  expected, because the search picks what the replay flatters.
- **The two splits of one round** are nearly equal on paper: 0.2% apart in the median. Measured, they were 2% apart in the median, but
  in one round of ten by more than 12%. So the replay finds the region, and the measurement decides. Some of that is luck
  with the compiler: the same logic, cut differently, can take 14% longer. The samples are another source: they miss the mean of a whole
  run by 0.3% to 6%, depending on the design.
- **The later rounds** paid off in eight of the 20 flows, by 5% to 21%. In the others the first round already had the best split,
  or one within 2% of it.

### What the flow costs

Minutes for the small designs and hours for the large ones, most of it in the compilers. Without the time that the steps waited for the
machine:

| design | units | rounds | whole flow | building the units | building the splits | largest process |
|---|---|---|---|---|---|---|
| C910 | 99 | 3 | 6.1 h | 71 min | 4.0 h | 3.9 GB |
| Earl Grey | 88 | 4 | 3.6 h | 23 min | 2.1 h | 3.4 GB |
| OpenPiton | 90 | 3 | 1.9 h | 23 min | 73 min | 8.3 GB |
| BlackParrot, 4 tiles | 77 | 4 | 1.7 h | 26 min | 57 min | 3.5 GB |
| C906, Vortex, E906 | 61 to 94 | 3 | 31 to 43 min | | | |
| Rocket, VeeR EH1, `clksoc_c8` | 37 to 59 | 3 or 4 | 17 to 28 min | | | |
| `mesh16`, `systolic16`, `mdsoc_4x2`, `picorv32_mc4` | 4 to 56 | 1 to 3 | 2 to 18 min | | | |

The searches take 10 s to 3 minutes per round, and the trace runs up to 28 minutes (Earl Grey, with five programs).

### Other computers

`autosplit.py scale` asks the replay what a computer that is not here would bring: more cores, or several machines with a delay between
them. Like the search for this machine it looks for the best split, for each computer anew. **Nothing in this section was run**, except
where it says "measured". The numbers stand for cores like the ones here, each with the caches that it has here.

**One chiplet per server.** This is the size that the simulator is meant for in the end: every server holds a die with tens of GB of
state, a cycle takes it about 0.1 s, and a message to the next server about 0.1 ms. No design here comes near that. So the replay
multiplies the time of all logic until 16 busy cores would need 0.1 s for a cycle. Which units run when, what they send and who
waits for whom stays as it was recorded. Speeds are in multiples of one core, which is replayed as well:

| design | s per cycle on one core | one server, 16 cores | four servers of 4 cores, 100 µs apart | the same, a die per server | largest unit |
|---|---|---|---|---|---|
| Earl Grey, five workloads | 1.58 | 4.6 | 4.5 | – | 5.5% |
| C910 | 1.60 | 7.0 | 6.9 | – | 10.0% |
| OpenPiton | 1.60 | 8.7 | 8.7 | – | 9.5% |
| Rocket, 8 cores | 1.60 | 10.3 | 10.3 | – | 8.5% |
| C906 | 1.58 | 4.4 | 4.4 | – | 16.2% |
| E906 | 1.57 | 5.7 | 5.6 | – | 10.2% |
| BlackParrot, 4 tiles | 1.59 | 7.3 | 7.3 | – | 11.7% |
| `clksoc_c8` | 1.53 | 5.7 | 5.7 | 5.5 | 13.1% |
| `mdsoc_4x2` | 1.43 | 7.1 | 7.1 | 7.1 | 13.2% |

- **The link does not count.** Four servers with four cores each are as fast as one server with sixteen. The search places units freely,
  and no longer has to hide the delay behind other work.
- **A die per server costs little.** With tens of GB for a die, memory asks for that anyway. `--dies` keeps each of the instances that
  it names on a machine of its own. The dies of `mdsoc_4x2` are equal, and the search puts each on one server without being told. The
  clocks of `clksoc_c8` differ in speed, and with them the work of its dies. The free search mixes them, and keeping them apart costs 4%.
- **Each die could be cut by itself.** A search that sees one die only, with every other die as one partition that takes no time, loses
  nothing here. Put together from such splits, `clksoc_c8` on four servers of four cores runs 7.5 times as fast as one core (searched
  all at once: 7.5), and Rocket with a server of two cores for each of its eight tiles 10.6 times (10.5). The split of one tile does
  as well for all eight. In `clksoc_c8`, whose dies run on different clocks, one split for all four costs 2% to 4%. This matters for
  designs that are too large to be analysed at once ([below](#what-could-come-next)).
- **The design sets the limit**, by its largest unit and by the chain of evals that wait for each other. In Earl Grey it is the chain: no
  unit has more than 5.5% of the work, and yet 16 cores are busy only 27% of the time. Units that suit four cores are too coarse for 16:
  the largest of `clksoc_c8` is 12% of the design. With `--parts 16` the tool cuts finer (the largest is then 4.6%), and in the same
  replay, without corrections from measured splits, 16 cores reach 8.8 times the speed of one instead of 6.0 (4.9 instead of 4.5 at its
  own size). On the four cores here, the best split from the finer units is 3% faster. Rocket with eight cores gains nothing certain. The
  integer pipeline of each of its cores is one module with 7% of the work, and the tool cuts a module without instances only if it is
  clearly larger than a partition. Its finer units also add up to twice the recorded work of the coarse ones, so the ratio the replay
  gives (11.3 instead of 10.4) says little. The other designs of the table still have the units for four cores.
- **What the replay leaves out** is that the cores of a server share its memory. A die of tens of GB fits no cache, so the bandwidth of
  the memory can become the limit before all cores are busy. For the same reason these multiples contain nothing of what more cores gain
  by their additional caches. In the measurements on this machine that is a good part of the speedup, as the next table shows.

**At their own size**, one core takes these designs 0.6 to 144 µs per cycle. That is measured, with everything in one partition, and the
multiples count from there. What was built for two and for four cores stands next to its replay:

| design | µs per cycle on one core | 2 cores: replayed | measured | 4 cores: replayed | measured | 8 cores, replayed | 16 cores, replayed | largest unit |
|---|---|---|---|---|---|---|---|---|
| Earl Grey, five workloads | 17.1 | 2.0 | – | 2.6 | 2.3 | 3.0 | 2.9 | 5.5% |
| C910 | 144.0 | 1.7 | – | 2.7 | 2.4 | 4.2 | 5.7 | 10.0% |
| OpenPiton | 78.5 | 2.2 | – | 4.1 | 3.8 | 7.0 | 8.7 | 9.5% |
| Rocket, 8 cores | 28.9 | 2.5 | 2.3 | 4.5 | 4.5 | 6.9 | 9.7 | 8.5% |
| Rocket, 4 cores | 11.2 | 2.1 | 2.0 | 3.5 | 3.4 | 4.4 | 4.7 | 16.7% |
| C906 | 18.2 | 2.8 | 1.5 | 3.5 | 3.2 | 3.8 | 4.1 | 16.2% |
| E906 | 13.5 | 2.3 | 2.0 | 2.7 | 2.5 | 2.7 | 2.7 | 10.2% |
| BlackParrot, 4 tiles | 29.1 | 2.8 | – | 4.5 | 4.2 | 5.8 | 6.6 | 11.7% |
| VeeR EH1 | 9.9 | 2.0 | 1.8 | 2.5 | 2.5 | 2.7 | 2.7 | 18.7% |
| Vortex | 6.4 | 1.6 | 1.4 | 2.3 | 2.2 | 2.7 | 2.5 | 7.4% |
| `clksoc_c8` | 15.5 | 2.3 | 1.9 | 3.4 | 3.3 | 4.8 | 6.6 | 13.1% |
| `mdsoc_4x2` | 4.0 | 2.9 | 2.1 | 4.9 | 4.5 | 6.9 | 7.3 | 13.2% |
| `picorv32_mc4` | 1.5 | 2.6 | 2.2 | 3.5 | 3.8 | 3.5 | 3.5 | 25.6% |
| `systolic16` | 0.6 | 1.8 | 1.6 | 1.8 | 1.8 | 1.8 | 1.8 | 8.1% |
| `mesh16` | 0.6 | 1.6 | 1.5 | 1.7 | 2.0 | 1.7 | 1.7 | 8.6% |

**How far that holds.** Measured splits for four cores corrected the replay, and there it agrees with the runs within 13%. For fewer
cores it promises too much. The split that it proposed for two cores was built for eleven designs and took 15% longer than replayed in
the median, that of the C906 nearly twice as long. Everything on one core takes 1.1 to 2 times as long as replayed, which is why the table
counts from the measured time.

What the replay misses are the caches. Each core has an L1 and an L2 of its own, and a partition finds more of its data there the smaller
it is. When one core runs all four partitions of a split by turns, their evals take 1.2 (C910) to 1.7 times (C906) as long as on four
cores. Part of the measured speedup is therefore more cache, and that is how Rocket with eight cores can run 4.5 times as fast on
four. On 8 and 16 cores the same effect should make the replay too careful, but nothing here can show that.

A second machine of four cores brings nothing at this size, even with a link of 2 µs (replayed for Rocket, `clksoc_c8` and the C906). With
16 times the work, one core included in the replay again, Rocket with eight cores (331 µs per cycle on one core) runs 3.6 times as fast on
one machine of four cores. Two and four such machines give 5.8 and 7.6 with 2 µs between them, 5.6 and 5.8 with 10 µs, and nothing more
than one machine with 50 µs.

The specs that this writes say which machine each partition belongs on. `HDLPDES_PROCS` starts a process per machine, so far only on one
computer. What waiting for the other machine costs, and whether guessing its messages would help, is the subject of
[OPTIMISM.md](OPTIMISM.md).

### Against a graph partitioner

The usual way is to cut a graph so that little crosses the cut and every part weighs the same. METIS got the same units with the
same measured costs, and edges weighted by bits, by bits that change, or by whether anything crosses at all, with 40 combinations of
method, balance limit and seed for each. All 120 splits of a design were replayed. Two were built and run in the sessions of the
results: the one with default options (edges weighted by bits that change), and the one that the replay found fastest. Time per
cycle, with the best split of the search as 1, everything about one design compiled with the same Verilator:

| design | METIS, default options: replayed | measured | best of 120: replayed | measured |
|---|---|---|---|---|
| Earl Grey | 1.25 | 1.23 | 1.17 | 1.13 |
| Rocket, 4 cores | 1.03 | 0.99 | 1.03 | 1.00 |
| Rocket, 8 cores | 1.02 | 0.99 | 1.02 | 0.99 |
| C910 | 1.08 | – | 1.03 | – |
| C906 | 1.42 | 1.36 | 1.23 | 1.22 |
| OpenPiton | 1.01 | – | 1.01 | – |
| VeeR EH1 | 1.30 | 1.24 | 1.12 | 1.13 |
| Vortex | 1.30 | 1.04 | 1.27 | 1.09 |
| E906 | 1.73 | 1.31 | 1.24 | 1.13 |
| BlackParrot | 1.47 | 1.57 | 1.25 | 1.04 |
| `clksoc_c8` | 1.50 | 1.39 | 1.15 | 1.09 |
| `mdsoc_4x2` | 1.00 | 1.05 | 1.00 | 1.04 |
| `picorv32_mc4` | 1.00 | 1.05 | 1.00 | 1.03 |
| `systolic16` | 1.30 | 0.98 | 1.26 | 1.05 |
| `mesh16` | 1.43 | 1.48 | 1.26 | 1.27 |

- **Where a design falls apart by itself** into tiles, cores or dies, METIS finds the same pieces: Rocket, `mdsoc_4x2` and `picorv32_mc4`
  are within 5%.
- **Where one core does most of the work**, partitions wait for each other within the cycle, which METIS does not see. There the search is
  23% to 57% faster than METIS with default options (Earl Grey, EH1, E906, C906, BlackParrot), except on Vortex (4%).
- **The best of 120** is 4% to 22% behind on the same designs. Picking it takes the replay already.
- **METIS does not know what can run.** On Earl Grey, the nine of its splits that the replay found fastest have the pin multiplexer and
  the debug module in one partition, like many proposals of the search
  ([why](#splits-that-could-not-be-built-or-were-slower-than-they-had-to-be)), and `gsplit` refuses them. The table has the tenth.
- **The replay has favourites.** It put METIS' default split of `systolic16` 30% behind, and in the run that split is 2% faster than ours.
  On Vortex, 30% became 4%.

## What made the splits faster

Most of the speed came from what the traces showed about the generated code and the runtime. The search only finds
what these allow.

### The generated code

- **Functions by activity** (`tools/regroup.py`). Verilator emits the logic of a clock domain as a few long functions
  that mix all instances. A gate on whole functions runs 10,000 statements because one input of one of them changed,
  and a quiet block next to a busy one costs its full price. With the change rates of the trace, the pass cuts the
  functions into statements and puts them together again: what rarely has to run by instance, the rest by the cycles in
  which it has to run. ESSENT (Beamer and Donofrio, DAC 2020) skips idle parts in the same way inside one
  single-threaded simulator.
- **Busy is not always.** At first everything that reads a signal which changes in more than 10% of the cycles went into one function. The
  Vortex GPU showed what that costs. Verilator had cut the logic that puts the words read from the register banks in their places into six
  functions, each run when its own inputs change. The pass made one function of 348 KB of them, which ran when any input changed and took
  2.5 times as long. Now the trace notes in which cycles each busy signal changes, so what a function will cost is known before it is
  made. Two groups of statements are joined only if running some of them in vain costs less than one more function. The same splits of
  VeeR EH1 and Vortex run 20% and 10% faster on four cores.
- **What that had missed.** A new split of Vortex was slower than the one before it, because of a function of 12,600
  operations that ran in every second cycle. Only six of them had to. They read a temporary of Verilator's, and the pass took a
  temporary without a change rate for one that never changes. A closer look at the functions showed more. Signals that change in
  fewer than 5% of the cycles were not recorded. The statements that belong directly to one instance were never cut, however many
  there were. And a value that one function computes for another had no price, although it has to be stored, compared and
  loaded again. All of that counts now. The same splits run 30% (`mdsoc_4x2`), 12% (`picorv32_mc4`, C906) and 5% to 7%
  (Rocket with four cores, Vortex, `clksoc_c8`, EH1) faster.
- **Copied logic as loose bits.** Logic between the units is copied into every partition that reads it. The copies had no names, and Yosys
  writes a net without a name as wires of one bit. The logic that puts the words from Vortex's register banks in their places is a few
  shifts of 384 bits. Its copy came out as 7,900 wires and took 13,400 clock ticks per cycle, more than all the work of any other
  partition. Under the names of the originals, and with their change rates, it takes 300. The same split of Vortex runs 14% faster for
  that. It hid in the costs as well: this logic had been the largest unit of the design by far (with this and the next change the whole
  flow now returns a split with 338k cycles/s, instead of 154k).
- **Values for a moment.** Verilator often clears a register first and sets it later in the same pass. With the two writes in different
  functions, the register changes twice in every cycle, so both functions and all readers run in every cycle, although nothing has
  changed in the end. Most designs have such pairs: the program counter of the PicoRV32, FIFOs and the debug module of the C906, the
  pipelines of Vortex. Now everything that lies between two writes of a variable goes into one function with them, unless that would
  be much. The same split of Vortex runs another 36% faster, from 155k to 240k cycles/s with both changes. Six other designs had
  little of either and run as before (±2%).
- **The price of looking.** To know whether Verilator's own code would be faster, the gate has to run it now and then. Where
  most logic rests, that takes up to 34 times as long (a partition of Earl Grey), and all other partitions wait for the one
  that tries. It used to time both for 256 evals out of every 8,192. Now a gate that clearly wins tries again only after up to
  63 such periods, older times count as well, and evals that others wait for count twice. The same splits run 10%
  (Earl Grey, `base`), 6% (OpenPiton) and 5% (C906, Vortex) faster, and the small designs between 2% slower and 2% faster.
  Never trying is no answer: with Verilator 5.032, whose own code is often faster on small designs, that would cost up to 45%.
- **Adaptive gate.** Each function is gated or not by its measured idleness, and a model goes back to Verilator's own
  code where that is faster. One setting now serves busy and sleeping workloads.
- **No gate where it cannot pay.** Even a gate that leaves everything to Verilator's code costs a little in every eval. A
  partition of `mdsoc_4x2` is done with a cycle in 2,100 clock ticks, and there a build without the gate is up to 6% faster. So
  the tool runs its best split once more with Verilator's code in all partitions. Those that hardly take longer that way are
  built without a gate as well, and the faster build stays. With Verilator 5.032 it brought 5% (`mdsoc_4x2`), 4% (`picorv32_mc4`) and 3%
  (`mesh16`). Large designs keep their gates: without one, the evals of the E906 and the C910 would take 2 to 11 times as long.
- **Whole instances where they can be.** The search moves units, so an instance that was opened for it is compiled from a netlist, and
  Verilator makes slower code of that than of the source. If all units of the instance end up in one partition anyway, the last step tries
  it as one unit again. That gained 1.7% (`mdsoc_4x2` with Verilator 5.032) and 1.5% (`picorv32_mc4`), and less than 0.5% elsewhere.
- **Decoder tables that woke themselves.** Verilator 5.050 and later turn a one-hot decoder into a table: clear the
  last entry, set the new one. The gate took large tables for memories, whose writes wake their readers whether or
  not anything changed. In Earl Grey's register file and pin multiplexer that closed a circle, and the decoder ran in
  every eval even while the chip slept. The table now counts as changed when its index does: 15–27% faster on the
  active workloads, three times as fast on `idle`.

### Evals and messages

- **Phased evaluation.** A partition evaluates 4 to 6 times per clock cycle, because its neighbours' values arrive in
  phases. Every eval used to settle all logic behind the inputs, which was half of the time of Earl Grey's slowest
  partition. Now an eval between two clock edges runs only the functions behind the ports it is about to publish. The
  same split runs 11–15% faster on the active workloads, 2% slower on `idle`.
- **Ports with only the bits that somebody reads** (`tools/cut.py`). Yosys makes a port of the whole wire where a cut
  goes through part of it. A bus to which each of eight cores contributes a slice went to all of their partitions in
  full, and each of them waited for the seven others. The automatic split of `clksoc_c8` at the time went from 13
  channels to 9 and from 191 words per round to 111, the units of `systolic8` from 143 channels to 37.
  Published cores have less of this: the units of the C906 went from 744 channels to 711.
- **No messages when the clock falls.** A channel is only used at the clock edges at which one of its values can change.
  That was worked out per channel, so one signal that changes at falling edges (a data input that reaches an output, a
  flop on the other edge, a reset that a test bench ends there) spread over nearly all channels: Earl Grey sent 52 of 65
  at both edges, VeeR EH1 all 28. It came to light because Earl Grey's replay promised far more speed than the splits had.
  Now each value has edges of its own, and what follows a reset does not take over its edges. Earl Grey has 4 such
  channels left. Whether a partition has falling-edge logic is also worked out per partition now, no longer for the whole
  design. The same splits run 5% (C906) and 7% (EH1) faster with both, and Earl Grey's do not.
- **No waiting for the enables of clock gates.** The latch in a clock gate has to see its enable before the clock rises again.
  An enable from another partition used to get an eval of its own for that, at its place in the time step, and the partition
  waited for it there. It can just as well come with the falling edge. OpenPiton's partitions now need nothing from each other
  within a clock cycle. That did not make them faster: nearly all of their time goes into the rising edge.
- **No second eval behind the clock edge.** After a rising edge, many partitions evaluated once more to settle what had been put
  off, although nothing that they publish needed it: up to 29% of a partition's time in the C906. The same splits run 7%
  (C906) and 9% (EH1) faster without it, and those of Earl Grey, together with the change before, 6% (`base`), 11% to 18% (`periph`,
  `crypto`, `cpu`) and 28% (`idle`).
- **One place for every value.** A value that mixes registers of several clock levels is sent once per level. In the C910, whose clock
  comes from a multiplexer, that is nearly every second port, and every message copied its values into the last values of the other
  channels. The channels now have the same message words for such values and share one copy of the last ones. In a split of the C910 from
  before that, each partition spent 68,000 to 109,000 clock ticks per cycle on its messages. In the final split, which also sends fewer,
  it is 12,000 to 21,000.

### The search

- **Units from a graph.** The first clusters of flat logic were greedy, by shared signals. On `systolic16` they put
  whole columns of pipeline registers into one unit that every row reads. No assignment of such units is a good
  split, so the search put everything into one partition (1.57M cycles/s). The graph finds the 16 rows of the array
  from connectivity alone, and the same search then reached 2.51M (2.97M with everything that came later).
- **Logic that everybody reads.** Cutting an instance into units leaves its own logic between them, and every unit
  computes for itself what it reads of that logic. In nearly all designs that is little. The C910's status table of 96
  physical registers is different: 32 selections over all entries stand between the entries, and every entry needs them. In
  eleven units, each spent 55,000 clock ticks per cycle on its copy of these selections, while the whole table in one piece takes
  60,000 to 80,000. (The copies had no names then, [see above](#the-generated-code), and would be cheaper today.) The trace showed the
  table as 70% of the design, so the tool cut it as finely as it could. Now an instance stays whole if a copy of its logic for every
  child would cost more than 15% of the instance (or as much as the instance itself, if that is larger than a partition). For the
  table it is five times the instance, for everything that the tool had opened in the other designs at most 8%, so their units are
  the same as before. The split of the C910 went from 4.5k to 13.9k cycles/s with this (17k with everything that came later).
- **Registers between the units.** Some registers belong to no unit, like the ones in `picorv32_mc4` that hold for each core what its
  neighbour stored last. They used to join the nearest unit, and as the search for the nearest one also went along the clock, that was the
  first unit for nearly all of them. So one of the four partitions got the registers of all cores, and more messages than the others. Now
  each register goes where it leaves the fewest bits to send, mostly to the unit that feeds it. The split of `picorv32_mc4` is 21% faster
  for that with Verilator 5.032 and 17% with the current one, as fast as the hand-made one.
- **A longer search.** One chain with a fixed time limit found splits 5–10% apart from run to run. Now 16 chains start
  from rough phases on fewer windows, and the budget is a number of replays per unit.
- **One correction per partition.** The first version corrected the cost of every unit with the times that the gate
  samples in the finished split. On 16 later splits of four designs, each predicted from the rounds before it, that
  was worse than no correction: 11.9% mean error against 9.0%. What a function costs depends on what runs beside it,
  and that changes with the split. One factor per partition gives 7.9%, and puts a new split in the right order
  against the older ones in 41 of 48 cases instead of 36. A ridge regression over all splits was no better.

## What arbitrary splits brought to light

Whoever makes a split by hand avoids what does not work. A search tries everything, and the unit-level trace cuts a
design in every place. That showed gaps in the rules and in the tools. None of them had touched a published result: those splits had
been compared with Verilator over the whole window in which they were timed.

### Wrong results

All fixed; each has a test in the regression (`tools/test.py`), named in brackets. Five showed in the designs measured
here, at unit level or in a candidate that the check then rejected. The others needed small designs built for the purpose
(`designs/rtl/`) or random ones (`tools/fuzz.py`, see below).

**Order of events in a time step**

- A bus driven from several partitions: the list of inputs to wait for at a derived clock edge kept one sender per port. At
  unit level, `clksoc_c8` was wrong from cycle 751 on (`clksoc_c8`).
- A value that mixes registers of two clock levels changes twice in a time step, and a third clock can sample it in
  between. It is now also published after the lower level (`clkmux`).
- Of two such versions for the same moment, the receiver could take the older one last. And logic that waited only for the
  final one did not notice when the early one had already brought the change (`clkmux`, random design 350).
- An output that follows a derived clock both at once (an open latch) and through registers on that clock, read by a third
  partition at that clock's edge. The value from between the two cannot be had, because the edge runs the registers. Such
  partitions are put together (random design 510).
- Data inputs change right after a clock has fallen, when a divider on falling edges can still sample the old values. Where
  the design allows that, they are events after those of all clocks (`latein`).
- A data input can also make a clock edge itself: as a clock that nobody has declared, as the select of a clock multiplexer, or as
  the enable of a gate without a latch. Partitions took the falling clock and the new inputs in one eval, and an edge of `ck | en` was
  gone. Now such inputs get an eval of their own. Registers on such a clock that need a value of the same moment from another
  partition are put together with it (random designs 3003 and 3008; 3009 for a divider that a data input resets). None of the real
  designs has inputs of this kind.
- A data input can also reset registers. It changes right after a falling edge, and a partition that had just evaluated that edge took
  the new value only with its next eval, the one for the rising edge. What samples the reset registers at that edge still saw their old
  values. Now such a partition settles in between (`pinrst`, random design 404). Of the designs here only Earl Grey has such inputs, two
  pins that reach the reset of the JTAG logic through the pin multiplexer. Its published split had been compared with Verilator, and was
  right.
- A clock that one module inverts and another one uses is falling-edge logic without a falling-edge flop. Its partition took
  the new data inputs together with the edge (`negclk`).
- Partitions skip falling edges on which they have nothing to do. Verilator can fold a clock multiplexer into the
  expression that triggers a register, and the check for such logic did not look there (random design 53). Nor did it look for
  logic that reads a clock as data: if nothing else had changed, that logic kept its value from before the clock fell (random
  design 6111).
- A module without instances that clocks registers of its own with a clock it derives was not opened, so that clock
  had no level (random designs 19 and 34).

**Latches**

- A latch that is open when its data changes. The change gate puts off logic behind registers until something needs it, and the
  next eval then applied the closing clock edge first: the latch kept the old value. Such partitions now settle before each
  clock edge. Clock gates do not need that, because their enables change right after the latch has closed (`latches`).
- The same within a time step: the latch's enable comes from another partition, at a later level than the clock edge that changed its
  data. The gate had put off the logic in front of the latch, and the enable closed it first. A partition now settles before it takes
  such an enable (random design 1097).
- A latch that a clock opens and a data input closes in the same moment. The inputs change right after the clock has fallen, so the
  latch is open for an instant and takes its data. The partition applied both in one eval and never saw it open (random design 1223).
- A latch that another partition's register closes in the moment in which its data changes too. It has to keep the old value, but
  the new one had already arrived. The flow now puts such a register and its latch into one partition (`latches`). The same
  happened with a clock that the partition makes for itself (random design 48), with a clock from another partition
  (random design 4, as the automatic flow cut it), and with the reset at time 0 (random design 502).
- The latch of a clock gate behind a divider. The divider's register closes it, so the gate's enable has to be there when that
  register is clocked. The analysis let it come later: `clksoc` at unit level was wrong within the first 1,000 cycles
  (`clksoc_units`).
- A register that takes its data through a latch in another partition, at the clock edge that opens the latch. Verilator
  settles the latch first; from another partition the new value comes too late. Such partitions are put together (random
  design 31).

**Reset and start**

- An asynchronous reset from another partition has no place in the order of a time step, since it would tie nearly every channel
  to the reset logic. A run now says how many words such a reset changed one edge late. With `"exact_resets": true` it is a
  signal like any other, if the split allows it, and the flow switches to that by itself when a check fails (`softrst`). The
  real designs here assert resets only at the start.
- With exact resets, the end of the reset counted as an event for every register that it resets, and held up clock edges
  (random design 524).
- A divider that a register on another clock resets. Its output can then change at two moments of a time step, after its own clock and
  after that register, but with exact resets only the first one counted, and the second edge came too late (random design 535). It is
  now one of the clocks without a level of their own ([below](#splits-that-could-not-be-built-or-were-slower-than-they-had-to-be)).
- What such a clock runs, Verilator updates in the same eval as the clock itself. So it must not read anything from another partition that
  can have changed before in the time step. The check for that took the last moment in which a value changes. A register that first takes
  a new value and is then reset in the same time step has two, and the first one was overlooked (random design 716).
- Registers with a start value and no reset lost it when their module was flattened, and logic behind such a register in
  another partition had the result for zero at the first edge. The runtime now builds the partitions again until the values
  they exchange before the start agree (`corner`).
- The first eval ran the write port of a memory, which has no reset, together with the reset of the registers in front of it (random
  design 43), and took data inputs before the reset that changes with them (random design 28).
- The release of the reset comes after the clock edges of its moment, but a partition applied it before the edges of other
  partitions' clocks. That matters if a divider has no reset (random designs 10, 21 and 36).

**The program**

- A split has the netlist of every module that it takes apart, and in it what the memories of these modules had read from files
  (`$readmemh`) when the design was elaborated. After a change of the program the tools kept the old split, and that went on running the
  old program. BlackParrot and Vortex have their memories in the top module, which is always taken apart. A split now knows these files,
  and the tools make it again when one of them changes (`memories`).

**The change gate**

- The gate handed over to Verilator's own code without telling it the current inputs, and an input that had returned to the value of
  Verilator's last eval went unnoticed. A split of Rocket was wrong from cycle 36,769 on, and 25% faster, because cores
  that go astray do less work (`HDLPDES_NBAGATE=5`, a mode that hands over all the time).
- Variables that take two values in one pass over the logic, cut into two functions; and logic that Verilator runs both
  behind the inputs and after the edge. Found by reading the code; no checked run was wrong.
- Intermediate results that several functions share. The pass behind a clock edge overwrote a variable that one had been computed
  from, and the functions that use it were not told. At unit level, one bit of the C910 was wrong from the 8,929th eval of its
  partition on (`HDLPDES_GATECHECK`).
- Regrouping dropped an assignment because the next one overwrites it, but the next one had a condition too (random design 20).

Three tests found most of these, and stay:

- The unit-level trace is compared with monolithic Verilator like any other split.
- `HDLPDES_GATECHECK=1` builds partitions that check their own gate: after every eval they compare all variables of the design with
  what Verilator's code makes of the same moment, and name the ones that differ. An error then shows where it happens, and not
  thousands of cycles later at an output.
- `tools/fuzz.py` makes small random designs with everything that can go wrong at a cut (divided, gated, inverted and multiplexed clocks,
  latches, memories, resets made by registers, two clocks with an uneven ratio), cuts them at random and compares outputs, exchanged
  values and registers with monolithic Verilator. About 1,100 of them went through the tools as these grew, and found the errors above
  that name one. Since the last fix, 285 new ones match, and the tool refused 6, whose resets in mid-run no split could follow.

The latches also showed a gap in the check. A run that records its outputs for the comparison settles all logic before every clock
edge, which a normal run does not do, so an error in what had been put off could not show. Each check now runs the split twice,
with and without recording, and compares a checksum of everything that the partitions publish.

### Splits that could not be built, or were slower than they had to be

- **Clock gates that are no module.** OpenPiton's clock gate has a synchronizer inside, so it is opened, and its latch
  and AND gate become loose logic. The AND gate was copied to all partitions that use the clock, the latch stayed
  where it was, and the clock then changed at several levels of a time step. The latch now goes where its gate goes
  (`clkgate`).
- **Clocks without a level of their own.** The edges of a divider behind a clock multiplexer come at one of two levels of the time
  step if the select changes with the clock, and a clock gate can depend on registers that it clocks itself. No fixed order of
  evals is right for what such a clock drives, and the tool refused these designs even as one partition. That logic is now left to
  Verilator's own loop inside one eval. If it needs values of the same moment from other partitions, they become one.
- **Clock gates behind a clock multiplexer.** The C910 runs on either its main clock or a divided one. To the rules for latches,
  every clock gate behind that multiplexer looked like a latch that closes in the moment in which its data changes, because
  the divider and the selects change together with all other registers. The tool put one unit after the other together
  until two partitions were left. But the data comes from registers on the same clock that closes the latch. When they
  change, the latch has been closed for one level, whichever edge it was. The tool now recognizes the same clock function
  in different partitions, and all 78 units of the C910 can stay apart (`clkmux`).
- **A clock multiplexer beside its dividers.** The C910 chooses between its main clock and a divided one inside the
  module that holds the divider. That module was copied into every partition that uses the clock, registers included.
  It is now flattened, as clock managers that clock themselves already were, and only the multiplexer is copied.
- **Loops behind the inputs.** Where Verilator sees a combinational loop, it cuts it at one variable and repeats the
  logic until that variable stays the same. Such loops are common in published cores and rarely real: the bits of one
  struct depend on each other. The gate gave up on such partitions, among them each of OpenPiton's four CVA6 cores.
  It now repeats the functions that depend on such a variable, 2 of 67 in a CVA6 core (`loops`).
- **Two drivers, one of them a constant.** The C910's interrupt wires are driven by the peripherals and, eight of
  them, by a constant 0 as well. Yosys then refuses the instance that drives them. The port now gets wires that nobody
  reads (`twodrv`).
- **Partitions that hardly ever look at their inputs.** One unit of the Vortex GPU has neither a clock nor anything to send,
  only outputs of the design. It never took a message, the buffers in front of it filled up, and the run stood still. A
  partition on a very slow clock can do the same to its neighbours. A thread that has to wait now empties its inputs, a
  buffer is as long as the receiver's clock needs, and if nothing moves for 60 s the run says who waits for whom and ends
  (`idle`).
- **Latches that are none.** Synthesis makes a latch of every variable that a block of logic sets only on the paths on which it
  uses it. OpenPiton has some. The rules for latches would put more units together for them. The tool now compares the select
  signals as decision diagrams, and where nobody can read such a latch while it is closed, it counts as logic (`loops`).
- **Splits that nothing can order.** An output can follow a clock of another partition through a gate while the flops
  on that clock run one phase later. If something else arrives between the two, the clock would have to be applied
  before and after it. `gsplit` refuses such a split, but only after a full analysis. The replay now sees them, and
  the search avoids them. One kind is left that it does not see, and only Earl Grey has it. The pin multiplexer makes the JTAG clock,
  and the strap registers decide from which pins. If the same partition makes this clock and uses it, the clock has no level of
  its own (see above), and its registers exchange values with a derived clock of another partition. `gsplit` refused 32 of the 40
  splits that the flow proposed for this, each after about 25 s, and the next best ones took their place. According to the replay, the
  best of the refused ones is 6% faster than the best one that was built.
- **Memory and time.** OpenPiton cut into units connects 72 million bits. Yosys' JSON reader takes 160 bytes for each,
  and the analysis died at 12 GB. Netlists now go to Yosys in its own text format, which takes 4.0 GB. The contents of
  long memories travel as names, because Yosys reads long constants in quadratic time (562 s for the C906, now 11 s).
  Yosys' `submod` took 10 to 13 minutes on OpenPiton in every round of the analysis; `tools/cut.py` replaces it. The whole
  analysis of an OpenPiton split, several rounds of it, now takes 7 minutes, that of an Earl Grey split 2 to 4.
- **Units that nobody reads.** A wrapper can ignore an input. Yosys drops the unit behind that input when it flattens the
  wrapper, and the analysis stopped because a unit was gone. Such units now stay (random design 329).
- **Units without a gate had no cost.** The trace knows no functions of a partition that the gate leaves alone, and it
  counted as free. It now costs the measured time of its evals.
- **A phase under the wrong number.** Before another partition's enable closes one of its latches, a partition settles in a step of its
  own. The trace counted that step as a phase and recorded all evals behind it one phase too late. At unit level only Earl Grey has
  such a step, and its flow stopped with an error (random design 1097).

**The baseline was too slow as well.** Our test bench evaluated monolithic Verilator four times per clock cycle: at both
edges, before and after the data inputs change. A model that only reacts to rising edges needs one evaluation per
edge, and a second one at the falling edge only where a clock gate or a second clock could sample in between. With that,
Verilator runs 1% faster on Earl Grey, 3% on Rocket with four cores and 2% to 25% on the small designs (the most on `mdsoc_2x2` with
5.032: 532k cycles/s instead of 425k). All numbers in this document use the corrected test bench. Results from before 2026-12-23 in the
other documents are that much too favourable to the splits.

## What did not help

- **Working ahead while waiting.** While a partition waits for messages, it can run functions behind the inputs that
  have arrived already. Nothing has to be rolled back: a function that keeps no value simply runs again. A prototype was
  exact on all five Earl Grey workloads and no faster (`base` 51.3k cycles/s against 51.4k). At most 8% of a
  partition's work could be done that way, and the gate then has to keep track of busy functions as well.
- **Grouping functions by instance, without activity**: Earl Grey x4cp 34% slower, Rocket 19%.
- **Smaller functions from Verilator itself** (`--output-split-cfuncs`), instance ports as barriers for its scheduler,
  and `-fno-dfg` (Rocket 23% slower).
- **Fewer evals between the clock edges.** A phase is evaluated when a message that it waits for has brought a change, also if its
  outputs do not depend on the changed signal. With a mask per signal, VeeR EH1's partitions leave out up to one in seven evals and
  take the same time (230k cycles/s before, 227k after): what is put off has to run a little later. Earl Grey (`base`) went from 91.4k
  to 88.2k.
- **Counting the cycles of equal partitions one by one.** Partitions with the same logic share one model. For the choice of its
  functions, a signal counts as changed in a cycle if it changes in any of them, so logic that is idle half of the time in each
  looks almost always busy. With the cycles of each partition counted for themselves, the evals of three equal dies in `mdsoc_4x2`
  are 11% shorter. The splits are not faster: +2% (`mdsoc_4x2`) and −6% (`picorv32_mc4`) with the current Verilator, −5% and 0%
  with 5.032. The partitions wait for each other in every cycle, so the slowest one counts and not the mean, and "changed in any
  of them" is the better guess for that.
- **Settling the inputs while waiting** for the next message: no change in the replays of four designs, none on EH1 and Earl Grey.
- **Not built, because the replay shows how little they can bring** (Earl Grey): taking the phases of a step in any order (1% less
  time), and knowing in advance which derived clocks rise in a cycle (1%, or 5% with a search of its own).
- **Cutting quiet logic out of busy statements.** Verilator folds logic that only one expression reads into that
  expression, so a quiet unit's logic can run with a busy statement. Cutting it out would save at most 7–13% of the
  operations that now always run, before the cost of the extra variables. Not built.
- **Code on huge pages.** The programs have up to 14 MB of code, more than the 2 MB for which the processor caches the addresses of
  4 KB pages. A preload library that moves the code to 2 MB pages makes the splits of Earl Grey and OpenPiton 5% faster, those of
  the C906 and Rocket 1%, and Verilator 8% (Earl Grey, 4 threads), 4% (C906, one) and 3% (C906, four). It helps both sides,
  so the results here do not use it.
- **Busy functions side by side in memory**, and what they write as well: within 1.5% of the same build without it (EH1, Vortex).
- **Shorter message buffers.** A channel has 64 slots, so its messages wander through the caches. With 4, 8, 16 or 32 slots, five
  designs are between 3% slower and 2% faster, which is within the noise.

## Limits

- **What the replay cannot see.** It adds up what the units cost on their own. If a quiet unit feeds a busy one in the
  same partition, Verilator folds its logic into the busy one's, and it runs whenever that does. In `regbank`, four idle
  register banks behind one busy output, one partition for everything takes five to seven times as long as the replay
  says. The flow notices that when it measures the split, and settles on two partitions.
- **The moment of the reset.** A simulation starts with all registers at zero, and the reset is asserted at time 0. A latch that
  this closes keeps something that was computed from these zeros. If its enable comes from another partition, it can hold
  the value from after the reset instead, until it opens again. A run says when the reset has changed such an enable. It does not say so
  if only the data of the latch come from another partition, where the same can happen (random designs 620 and, cut into dies, 101).
- **A clock that is high before the start**, such as an inverted one. Whether it has a rising edge at time 0 depends on how Verilator
  simplified the logic in front of it, in the monolithic model as well as in a partition. A memory, which has no reset, can then be
  written at time 0 in one of them and not in the other (random design 5014).
- **Resets in mid-run.** With exact resets, a run follows the resets that registers make, with one exception: such a reset comes in
  the moment in which a derived clock has an edge. Verilator then runs the registers that it clears together with those on
  that clock, which still see the old values. In another partition they can see the cleared ones. And a divider that is cleared
  while it rises shows this edge to nobody. Only registers that the reset does not clear as well can notice the difference. One
  random design was wrong for this reason (3041). The run does not say so, only the comparison with Verilator does.
- **At most 32 clock inputs**, divided clocks not counted. The tool refuses more at the start.
- **Constants across a cut** are sent like any other value, before the first eval. If an asynchronous reset is always active,
  Verilator notices that in the whole design and applies it once at the start. A partition that gets this reset through a port waits
  for an edge that never comes. One bit of Earl Grey's JTAG logic, in an instruction register that nothing clocks, is therefore 0
  instead of 1. The tool's last check reports it. It is the only difference, after 400,000 cycles as after a million.
- **One program.** A split fits the program in its trace ([above](#another-program)). If a memory in a module that the split takes apart
  reads a file, a change of that file needs a new build. The tools notice it, unless the name of the file is computed; then they say so.
- **More cores and more machines** are replayed only ([Other computers](#other-computers)), and at most 64 partitions. A design can also
  be too small for that. In `mdsoc_4x2`, an eval of a unit for 16 cores takes about 250 clock ticks, and recording it costs a good part of
  that. The recorded times then add up to 35,000 ticks per cycle, where the units for four cores need 5,000 to 7,000, and a replay of
  them promises too much.
- **Size.** The analysis works on the flat design, and every unit and every candidate is compiled. For the C910, the two unit-level builds
  took 20 and 51 minutes on two cores, and the two splits of a round 42 to 103 minutes, with up to 3.9 GB for one process. The search
  itself takes 2 minutes. Equal units are compiled once, but only until they have change rates of their own: 62 of the C910's 96 units
  were different in the first build, 98 of 99 in the second. OpenPiton took up to 8.3 GB, because the tool reads a netlist of 707 MB into
  Python. With 22 and 13 million bits of state both are small next to a chiplet with tens of GB. Such a design has to be taken apart die
  by die ([below](#what-could-come-next)), and the tool cannot do that yet.
- **Large flat blocks.** A block that is one module without instances is cut only if it is larger than a partition.
- **Memories assigned in very long loops** (more than 1,024 rounds, mostly a reset) keep their partition ungated with
  current Verilator, which queues such assignments. None of the large designs here has one.

## What could come next

- **One die at a time.** For chiplets with tens of GB each, a flat analysis and one build of everything are out of reach. But the dies
  are known, so a first run could have a partition per die and record what crosses between them. Each kind of die would then be cut,
  traced and searched for the cores of one server by itself, with the recorded messages as its input, and equal dies only once.
  According to the replay, the splits would be as good as those of one search over all dies ([above](#other-computers)).
- **Put off what nobody waits for.** After a clock edge, a partition runs all logic behind its registers before it publishes what
  the others wait for. If only the part that these outputs need came first, and the rest in slices while the partition waits,
  the replay promises 6–10% less time per cycle for Earl Grey, 9–16% for EH1, 12–15% for the C906 and 4–7% for
  Vortex (for a first part of 70% to 10% of the logic, and without the cost of the bookkeeping). Publishing before the rest
  runs, in the same eval, gives 1–6% on one machine. Between machines it is worth more, because messages then travel while
  the sender still works: with 16 times the work of `mdsoc_4x2`, `clksoc_c8` and EH1 on two machines of two cores each (10 µs
  between them), the replay goes from 2.61 to 3.25, 2.45 to 2.65 and 1.57 to 1.73 times one core. The gate already does this with
  logic that inputs and registers share.
- **Clock gates as enables.** The latch of a clock gate is why most partitions have to evaluate at the falling edge, which takes
  8–17% of their time in the C906 and EH1. A gate whose enable comes from registers on the same clock could be a condition
  on the registers behind it.
- **Several machines.** The search can place the cut between two machines where few values cross and where the delay hides behind
  other work. It does not yet know which messages can be predicted ([OPTIMISM.md](OPTIMISM.md)), and nothing has run on two computers.
- **Learning from refused splits.** When `gsplit` refuses a proposal, the search strikes out that one assignment, and its next
  proposals are mostly neighbours that fail for the same reason. It could learn from the refusal which units have to be together. So far
  only Earl Grey would gain from it, up to 6% according to the replay.
- **Units in two places.** Small logic that many partitions read (reset synchronizers, counters, decoders) could be copied. The search
  only moves units.
