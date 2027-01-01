# Related work

Survey of 2026-12-22: parallel and distributed RTL simulation, and the discrete-event protocols behind it.
All numbers are the authors' own, on their machines, designs and Verilator versions. None was reproduced
here, and they cannot be compared directly with each other or with this repository's results.
[Sources](#sources) says how much of each paper was read.

- [Conclusions](#conclusions)
- [Closest systems](#closest-systems)
- [Precedents for what is used here](#precedents-for-what-is-used-here)
- [What is different here](#what-is-different-here)
- [What the literature says about our claims](#what-the-literature-says-about-our-claims)
- [Protocols: what changed since the 1990s](#protocols-what-changed-since-the-1990s)
- [Several machines](#several-machines)
- [Sources](#sources)

## Conclusions

1. **The parts are known; the combination was not found.** No published system turned up that runs
   Verilator-compiled partitions under an asynchronous conservative protocol, takes the lookahead from the
   clocks, lets derived clocks cross partitions, and also runs as several processes. The nearest relatives
   share a part each: P²SIM (partitioning by activity on CPUs), Parendi (a Verilator fork that partitions
   and handles gated and divided clocks), Lotus (Chandy–Misra–Bryant with "unchanged" tokens) and
   Metro-MPI (Verilator models on many machines).

2. **The best Verilator is not the best CPU simulator.** In P²SIM's comparison on Rocket with 1 to 4
   cores, three simulators beat Verilator's best thread count: P²SIM by 4.4–8.2×, RepCut by 2.8–3.8×, and
   GSIM by 2.6–4.4× with a single thread. None of them has been measured here. All three read FIRRTL, so
   Earl Grey (SystemVerilog) is out of their reach. Rocket is not.

3. **Their Verilator baselines need care.** Parendi's authors reran RepCut's Rocket comparison. With the
   stock test driver Verilator ran at ≈10 kHz and RepCut at ≈50 kHz. With a driver free of DPI calls, and
   the design's print statements removed, Verilator reached 276 kHz and RepCut 75 kHz. P²SIM does not
   describe its test driver. Verilator runs its four Rocket cores at 47.5 kHz on a Xeon 8575C, while the
   four tiles here run at 169 kHz on a desktop CPU from 2012, in a different configuration and with a
   different workload. Only one design with one test driver can settle the order. The harness here has no
   DPI calls (`tools/gen_rocket.py`) and would do.

4. **That gating did not help on Rocket was a limit of the gate, not of the design.** `tools/nbagate.py` used to
   skip whole functions as Verilator emits them, and on Rocket only 1–9% of the function runs changed nothing. GSIM
   skips much smaller groups, 20 to 50 nodes at most, and reports that this "significantly improves performance for
   all designs", Rocket among them. The same now holds here: `tools/regroup.py` cuts Verilator's functions into
   groups of statements that have to run in the same cycles. With it, the automatic splits of Rocket run 1.78 times
   (four cores) and 1.47 times (eight) as fast as the best Verilator, and one partition on one core 1.7 and 1.3
   times as fast as Verilator with one thread.

5. **A conservative protocol is a sound choice at this grain.** The well-known negative result (Soulé and
   Gupta, 1991) is about one logical process per logic element. Here a logical process is a compiled
   partition that computes for thousands to hundreds of thousands of processor cycles between messages.
   Lotus chose the same protocol for its FPGAs in 2026, after its predecessor ASH had used Time Warp.

6. **Conservative between cores and optimistic on the link has precedents.** Chamberlain proposed this
   split for networks of workstations in 1995, and Clustered Time Warp of the same year ran Time Warp
   between clusters of gates and a sequential simulator inside each. Predicting only what crosses a slow
   link, with rollback on a miss, was published for simulator–accelerator links in 2005. What is missing
   here is a result on two real machines; Metro-MPI and FireAxe have such results.

7. **Most of the Earl Grey gain comes from skipping work, not from running in parallel.** One gated partition on
   one core is 6.8 to 9.1 times as fast as Verilator with one thread on the four busy workloads, and the four
   partitions on four cores are 2.1 to 3.1 times as fast as that one. Verilator has gated its input logic since
   5.050. If it gated its clocked logic as well, only the second factor would remain, and only as far as it exceeds
   what Verilator's own threads give. That is a reason to offer the gate upstream (ROADMAP, phase 5). For
   regressions, which run many simulations side by side, the gate is already the larger part of the result
   ([Throughput](#what-the-literature-says-about-our-claims)).

The experiments that follow from this are in the ROADMAP, under
[Review of 2026-12-22](ROADMAP.md#review-of-2026-12-22).

## Closest systems

| system | input | synchronization | skips inactive logic | clocks | runs on |
|---|---|---|---|---|---|
| Verilator, `--threads` | SystemVerilog | static schedule of macro-tasks | input logic only, since 5.050 | any | one machine |
| RepCut (2023) | FIRRTL | replicates logic until one exchange per cycle remains; barriers | no | one ("does not support multiple clocks or any sort of logic on clock signals", README) | one machine |
| GSIM (2025) | FIRRTL | single thread | groups of nodes | not discussed | one core |
| P²SIM (2026) | FIRRTL, through GSIM | two barriers per cycle | blocks; the partitioner weights them by activity | not discussed | one machine |
| Parendi (2025) | Verilog, through a Verilator fork | bulk-synchronous | no | one top-level clock, any number of gated or divided ones | up to 4 Graphcore IPUs |
| Metro-MPI (2023) | Verilog, one Verilator model per tile group | lockstep, one round of messages per cycle | no | not discussed | many machines |
| FireAxe (2024) | Chisel, on FPGAs | tokens per cycle (conservative) | – | – | several FPGAs and hosts |
| Switchboard (2024) | one prebuilt simulator per block | none: latency-insensitive queues, not cycle-exact | – | – | many machines |
| Lotus (2026) | C++ dataflow programs, or Verilog through Verilator | Chandy–Misra–Bryant in hardware | tasks | – | 8 FPGAs |
| ASH (2023) | Verilog | Time Warp in hardware | tasks | – | 256 simulated cores |
| **this project** | Verilog that Yosys and Verilator both read (SystemVerilog through sv2v) | Chandy–Misra–Bryant, two waits per cycle, no barrier | functions (`nbagate`) | several inputs at any ratio; derived clocks may cross partitions | one machine; several processes over TCP |

GPU, wafer-scale and folding simulators solve a different problem but set the bar for absolute speed. GEM
maps a synthesized gate-level netlist to a GPU (up to 64× the best CPU simulators in its abstract, 5–40×
in its README), without latches or asynchronous logic. WaferSim runs single-clock designs on a Cerebras
WSE-2 at up to 18.5× Verilator. FoldSim folds repeated instances onto one FPGA.

## Precedents for what is used here

| here | earlier work |
|---|---|
| "unchanged" messages that only carry a horizon | null messages (Chandy and Misra, Bryant, late 1970s); null tokens in Lotus |
| module instances as partitioning units, opening up the ones that are too large (`ipart`) | Li and Tropper 2007 and 2009, on gate-level Verilog: 1.65× on two machines, 1.91× on four |
| compiled partitions under a PDES kernel | SAVANT / TyVIS / WARPED (VHDL to C++); Wang and Tropper 2006 (gates to C, 13–37% less run time than interpreting) |
| partitioning from a profile or trace of the design | pre-simulation (Chamberlain and Henderson 1994); Alt and Wilsey 2014, from the WARPED group; P²SIM |
| replicating combinational fan-in | RepCut |
| conservative between cores, optimistic on the link | Chamberlain 1995, as a proposal; Clustered Time Warp 1995 (Time Warp between clusters, sequential inside) |
| the reverse, optimistic inside a machine and conservative between machines (the ROADMAP's first plan) | Local Time Warp 1993 |
| predicting only the messages that cross the link | Lee et al. 2005 |
| skipping logic whose inputs did not change | ESSENT 2020, GSIM, P²SIM; ASH and Lotus in hardware |
| one compiled model for identical partitions | Dedup 2024 (inside one simulator); Switchboard |
| same-step channels stay in one process (`procmap`) | Lotus: "any two tasks that communicate with a same-cycle edge must be placed on the same FPGA" |
| lookahead from a pipeline of registers | Lotus: coarsening and temporal unrolling, found by its compiler. Here the spec declares it |

P²SIM is closest to the automatic partitioner here (`tools/autosplit.py`). The differences: P²SIM partitions
a graph whose weights come from co-activity signatures, while `autosplit` searches by replaying the
asynchronous runtime on a trace. P²SIM's units are blocks of logic, while `autosplit` starts from module
instances. P²SIM profiles the first 2% of the cycles, which on Earl Grey would be mostly boot.

## What is different here

- **Messages carry times and horizons.** RepCut, P²SIM and Parendi make all threads meet every cycle, and
  Metro-MPI exchanges a round of messages every cycle. Here a partition waits only for the channels that
  its next evaluation can sample.
- **Several clocks and derived clocks.** Clock inputs may run at any ratio. Dividers, latch-based gates,
  run-time DFS dividers and clock muxes may sit on either side of a cut. The phases reproduce Verilator's
  order of events within a time step. Parendi supports gated and divided clocks too, under one top-level
  clock. Derived clocks as such are therefore not a unique feature.
- **Combinational paths between partitions, of any depth,** as long as no loop forms within one phase.
  RepCut removes such paths by replication. FireAxe's exact mode takes chains of at most two. Lotus keeps
  them inside one FPGA. Metro-MPI leaves them to the designer.
- **No new compiler.** Yosys analyses the design, Verilator compiles the partitions, and two passes
  rewrite the generated C++. FIRRTL is not needed. The price is that a Verilator release can change the
  generated code under the passes, as 5.050 did.
- **Results come only from splits that match** the monolithic simulator cycle by cycle.

## What the literature says about our claims

- **Compilers.** Verilator and the partitions are both compiled with g++ `-O2 -march=native`, and only
  Verilator's thread profile was tried. Verilator's guide expects about 10% from clang and 5–15% from
  compiler PGO. RepCut nearly doubled its speed on its largest design by going from clang 10 to clang 14.
  "Best Verilator" in the README therefore means best over versions, threads and hints, not over
  compilers.
- **Caches.** Dedup finds the last-level cache to be the main limit on simulation throughput: 48
  independent simulations on 48 cores gave only about 12× the throughput of one. ARMOR measures
  Verilator's models as 76% front-end bound (47.6% for its own). Cutting and gating a model both relieve
  the instruction cache, and every result here comes from one CPU with 6 MiB of L3. A CPU with larger
  caches could change the ratios.
- **Throughput.** Regressions run many independent simulations side by side, and there a split is not always the
  best use of four cores. Four copies of one gated partition, one per core, simulate 1.5 times as many cycles per
  second together as the split on Earl Grey and the C910, and 0.83 to 0.92 times as many on Rocket with eight
  cores, BlackParrot and `mdsoc_4x2` ([PARTITIONING.md](PARTITIONING.md#one-long-run-or-many-short-ones)). Four
  gated copies are 1.3 to 8.4 times as fast as four copies of Verilator with one thread. Sharing the cache costs
  about 6% per copy here, far less than in Dedup's experiment, which used 48 cores.
- **Scale.** On Parendi's x64 machines, hiding the cost of a barrier takes "hundreds of thousands of
  instructions per thread". `mdsoc_4x2` scales 4.4× from 1 to 4 threads here at only about 2,800 TSC
  cycles per simulated cycle, without a barrier. That suggests that this runtime can use finer partitions
  than bulk-synchronous simulators, but nothing here has run on more than 4 cores.
- **Load balance after gating.** Lotus reports the effect seen here: skipping inactive work cut the
  instructions 3.3× on its multicore benchmark but gave only 2.3× in speed, because idle time grew to 60%,
  "primarily due to load imbalance". P²SIM gains 20–30% from balancing by activity.
- **Designs.** RTLMeter is the benchmark suite of Verilator's own developers. Five of the designs here come
  from it, with its programs: C906, C910, EH1, OpenPiton and Vortex. They run in this repository's own test
  bench, though, so their speeds cannot be set against results published for RTLMeter.

## Protocols: what changed since the 1990s

Soulé and Gupta built a conservative parallel logic simulator and found it about three times slower than a
parallel event-driven one with a central clock. Their logical processes were single logic elements, so the
protocol's overhead weighed heavily. Keller, Rauber and Rederlechner reimplemented that simulator for a
machine with uniform memory access time and reported substantially higher speedups, which suggests that
data structures and memory access were a large part of the cost. In the 2017 retrospective of the field,
Unger writes that "fine grained applications such as VLSI simulations with static communication graphs
could more cost effectively be served by conservative mechanisms such as CMB".

The distributed Verilog simulators of the 2000s found here used Time Warp at gate level. DVS (2003)
reached 1.4× on five machines and was still slower than Icarus Verilog on one. DSIM (2005) sped up 27.84×
from 3 to 33 processors on 1.2 million gates, which includes the effect of the added memory and cache. XTW
(2005) made Time Warp's event queues and rollbacks cheaper.

The step that matters for this project is the grain. A compiled partition does the work of many thousands
of gates between two messages, and its communication graph is static and known at compile time. This
repository's own measurements agree: on one machine the conservative runtime beats its Time Warp prototype
by 10–39% (ROADMAP, *Optimism on gated splits*).

## Several machines

- **Metro-MPI** cuts a tiled chip at its network-on-chip and runs one Verilator model per group of tiles,
  in lockstep, with one round of MPI messages per simulated cycle. It simulated 1,024 cores on 22 machines
  with a fast interconnect (100 Gbit/s Omni-Path). The designer chooses the boundary and has to understand
  its combinational paths.
- **FireAxe** partitions a design over several FPGAs. Its exact mode is a conservative token protocol. Its
  fast mode adds one cycle of latency at latency-insensitive boundaries, which about doubles the speed for
  an error of 0.2–6.6% in cycle counts. A mode like that could be offered here for cuts at AXI, TileLink
  or credit-based links, clearly marked as inexact.
- **Switchboard** connects prebuilt simulators through queues without synchronizing them. It simulated a
  million small cores, but it is not cycle-exact.
- **SimBricks and SplitSim** synchronize neighbours pairwise and use the link latency as lookahead.
  SplitSim's profile shows, for every connection, who waits for whom and for how long. `gsplit.py profile`
  reports only idle time per partition; the wait per channel would show which cut to fix.
- **Prediction.** Lee et al. let one side of a slow link run ahead on predicted responses and send its own
  messages in one burst. Their model gives 16.75× with perfect prediction, 9.33× at 96% and 3.56× at 80%.
  They advise that the side where the data originates should lead, because write data cannot be predicted.
  This repository's hybrid prototype fits that picture: 6× the conservative runtime at 50 µs one way. It
  ran on one computer, over real TCP connections with an artificial delay (`netem`).
- **Latency matters only without prediction.** In that prototype the hybrid slows down from 30.6k to 29.6k
  cycles/s on Earl Grey `base` when 50 µs are added to the link, and to 25.5k at 1 ms. The conservative
  runtime falls from 13.7k to 4.8k and 0.3k. Prediction and a fast link are therefore two ways to buy the
  same thing. The hybrid can start on plain TCP, while a faster transport helps mostly where nothing is
  predicted.
- **Transport.** No published small-message latency was found for software RoCE on gigabit Ethernet. It
  has to be measured before choosing between it and TCP. What such hardware allowed a dedicated driver
  twenty years ago is a guide: GAMMA reports 6.1 µs one way over a direct cable and 10.8 µs through a
  switch (Intel PRO/1000).

Commercial simulators are moving the same way. Cadence announced an Xcelium app for distributed simulation
of multi-die designs in July 2025 and claims up to 3×. Synopsys sells fine-grained parallelism in VCS
(vendor claim: 3–5× at RTL) and described HyperSim, which spreads one simulation over 4 to 16 cores, in
November 2026. The pages read do not describe the synchronization protocol.

## Sources

How each was read: **full**, **part** (the sections cited here), **abstract**, or **summary** (a search
result or a citing paper; numbers not checked against the original).

Parallel RTL simulation on CPUs:

- P²SIM: K. Zhou et al., *Activity-Aware Partitioning for Effective Multi-Threaded Event-Driven RTL
  Simulation*, DAC 2026. [Paper](https://yibolin.com/publications/papers/SIM_DAC2026_Zhou.pdf),
  [code](https://github.com/pku-liang/p2sim). Full.
- GSIM: L. Chen et al., *GSIM: Accelerating RTL Simulation for Large-Scale Designs*, DAC 2025.
  [Paper](https://arxiv.org/abs/2508.02236), [code](https://github.com/OpenXiangShan/gsim). Part.
- RepCut: H. Wang and S. Beamer, *RepCut: Superlinear Parallel RTL Simulation with Replication-Aided
  Partitioning*, ASPLOS 2023. [Paper](https://escholarship.org/uc/item/1345b80b),
  [code and README](https://github.com/ucsc-vama/essent/tree/repcut). Full.
- ESSENT: S. Beamer and D. Donofrio, *Efficiently Exploiting Low Activity Factors to Accelerate RTL
  Simulation*, DAC 2020. [Paper](https://escholarship.org/uc/item/64x147r1),
  [code](https://github.com/ucsc-vama/essent). Summary, README read.
- Dedup: H. Wang, T. Nijssen and S. Beamer, *Don't Repeat Yourself! Coarse-Grained Circuit
  Deduplication to Accelerate RTL Simulation*, ASPLOS 2024.
  [Paper](https://escholarship.org/uc/item/0t72f27j). Part.
- ARMOR: J. Tang et al., *ARMOR: Accelerating RTL Simulation by Mitigating the Front-End Bottleneck
  Using Node Compression*, 2026. [Paper](https://arxiv.org/abs/2608.08462). Part.
- Verilator: [change log](https://verilator.org/guide/latest/changes.html),
  [guide on simulation speed](https://verilator.org/guide/latest/simulating.html),
  [RTLMeter](https://github.com/verilator/rtlmeter). Part.

Accelerators:

- Parendi: M. Emami, T. Bourgeat and J. Larus, *Parendi: Thousand-Way Parallel RTL Simulation*,
  ASPLOS 2025. [Paper](https://arxiv.org/abs/2403.04714). Part.
- Lotus: F. Elsabbagh, J. Emer and D. Sanchez, *Lotus: A Multi-FPGA Task Dataflow Architecture to
  Accelerate Cycle-Level Simulation*, ISCA 2026.
  [Paper](https://people.csail.mit.edu/sanchez/papers/2026.lotus.isca.pdf). Full.
- ASH: F. Elsabbagh et al., *Accelerating RTL Simulation with Hardware-Software Co-Design*, MICRO 2023.
  [Record](https://dspace.mit.edu/handle/1721.1/153269). Summary, and as described in Lotus.
- GEM: *GEM: GPU-Accelerated Emulator-Inspired RTL Simulation*, DAC 2025.
  [Page](https://research.nvidia.com/publication/2025-06_gem-gpu-accelerated-emulator-inspired-rtl-simulation),
  [code](https://github.com/NVlabs/GEM). Abstract and README.
- WaferSim: S. Gholami Shahrouz, Y. Luo and V. Betz, *WaferSim: Exploiting Wafer-Scale Spatial
  Architectures for Massively Parallel RTL Simulation*, 2026. [Paper](https://arxiv.org/abs/2612.14096). Part.
- FoldSim: C. Wang et al., *FoldSim: Scaling Cycle-Exact RTL Simulation with Hierarchical Folding and
  Static Scheduling*, 2026. [Paper](https://arxiv.org/abs/2611.26472). Abstract.

Several machines:

- Metro-MPI: *Fast Behavioural RTL Simulation of 10B Transistor SoC Designs with Metro-MPI*, DATE 2023.
  [Paper](https://past.date-conference.com/proceedings-archive/2023/DATA/170.pdf). Full.
- FireAxe: J. Whangbo et al., *FireAxe: Partitioned FPGA-Accelerated Simulation of Large-Scale RTL
  Designs*, ISCA 2024. [Paper](https://par.nsf.gov/servlets/purl/10520473). Full.
- Switchboard: S. Herbst et al., *Switchboard: An Open-Source Framework for Modular Simulation of Large
  Hardware Systems*, 2024. [Paper](https://arxiv.org/abs/2407.20537). Part.
- SimBricks (2020) and SplitSim (2024): [SimBricks](https://arxiv.org/abs/2012.14219), summary;
  [SplitSim](https://arxiv.org/abs/2402.05312), part.
- J.-G. Lee et al., *A Prediction Packetizing Scheme for Reducing Channel Traffic in Transaction-Level
  Hardware/Software Co-Emulation*, DATE 2005. [Paper](https://arxiv.org/abs/0710.4701). Full.
- GAMMA (Genoa Active Message Machine): [project page](https://www.disi.unige.it/project/gamma) with its
  latency table. Part.
- Cadence, [Xcelium Distributed Simulation App](https://www.cadence.com/en_US/home/company/newsroom/news-stories/xcelium-distributed-simulation-app-accelerates-multi-die-simulations-up-to-3x.html).
  Summary. Synopsys, [VCS](https://www.synopsys.com/verification/simulation/vcs) and
  [VCS HyperSim](https://www.synopsys.com/blogs/chip-design/vcs-hypersim-scaling-soc-verification.html). Part.

Discrete-event protocols and logic simulation:

- L. Soulé and A. Gupta, *An evaluation of the Chandy–Misra–Bryant algorithm for digital logic
  simulation*, ACM TOMACS 1991. [doi:10.1145/130611.130613](https://doi.org/10.1145/130611.130613). Abstract.
- J. Keller, T. Rauber and B. Rederlechner, *Scalability Analysis for Conservative Simulation of Logical
  Circuits*, about 1997. [Paper](https://www.fernuni-hagen.de/pv/docs/97-08/vlsi_final.pdf). Abstract.
- M. Bailey, J. Briner and R. Chamberlain, *Parallel logic simulation of VLSI systems*, ACM Computing
  Surveys 1994. [doi:10.1145/185403.185424](https://doi.org/10.1145/185403.185424). Abstract.
- R. Chamberlain, *Parallel Logic Simulation of VLSI Systems*, DAC 1995.
  [Paper](https://cecs.uci.edu/~papers/compendium94-03/papers/1995/dac95/pdffiles/09_1.pdf). Full.
- R. Chamberlain and C. Henderson, *Evaluating the use of pre-simulation in VLSI circuit partitioning*,
  PADS 1994. Summary (as cited by Li and Tropper).
- H. Avril and C. Tropper, *Clustered Time Warp and Logic Simulation*, PADS 1995.
  [Paper](https://www.cs.mcgill.ca/~carl/clusteredtimewarp.pdf). Part. It also describes Local Time Warp
  (H. Rajaei, R. Ayani and L.-E. Thorelli, PADS 1993), which is cited here from it.
- L. Li, H. Huang and C. Tropper, *DVS: An Object-Oriented Framework for Distributed Verilog
  Simulation*, PADS 2003. [Paper](https://www.cs.mcgill.ca/~carl/dvs.pdf). Part.
- Q. Xu and C. Tropper, *XTW, a parallel and distributed logic simulator*, PADS 2005.
  [Paper](https://www.cs.mcgill.ca/~carl/xtwpads.pdf). Full.
- L. Zhu et al., *Parallel Logic Simulation of Million-Gate VLSI Circuits*, MASCOTS 2005.
  [Paper](https://www.cs.mcgill.ca/~carl/milliongate.pdf). Full.
- J. Wang and C. Tropper, *Compiled Code in Distributed Logic Simulation*, WSC 2006.
  [Paper](https://www.cs.mcgill.ca/~carl/cidvs.pdf). Full.
- L. Li and C. Tropper, *A Design-Driven Partitioning Algorithm for Distributed Verilog Simulation*,
  PADS 2007. [Paper](https://www.cs.mcgill.ca/~carl/designdrivenpartitioning.pdf). Full. *A Multiway
  Design-driven Partitioning Algorithm for Distributed Verilog Simulation*, SIMULATION 85(4), 2009.
  [Paper](https://www.cs.mcgill.ca/~carl/multi.pdf). Part.
- A. J. Alt and P. Wilsey, *Profile Driven Partitioning of Parallel Simulation Models*, WSC 2014.
  [Paper](https://par.nsf.gov/servlets/purl/10350991). Full.
- R. Fujimoto et al., *Parallel Discrete Event Simulation: The Making of a Field*, WSC 2017.
  [Paper](https://www.cs.cmu.edu/~bryant/pubdir/wsc17.pdf). Part.
- SAVANT / TyVIS / WARPED: [JPDC 2002 paper](https://www.scribd.com/document/480736673/jpdc02-savant-pdf),
  [TyVIS](https://github.com/wilseypa/tyvis). Summary.
