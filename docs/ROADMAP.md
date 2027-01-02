# Roadmap: partitioned, optimistic simulation of compiled RTL

Status: proposal of 2026-11-20, updated since. [Progress](#progress) is the running record, oldest entries
first. [Phases](#phases) gives the state of each step, and [Review of 2026-12-22](#review-of-2026-12-22) the
open findings and the next experiments. [PARTITIONING.md](PARTITIONING.md) describes the automatic partitioner
of December 2026 with its results, [OPTIMISM.md](OPTIMISM.md) what optimistic execution is worth between
machines, and [RELATED_WORK.md](RELATED_WORK.md) compares the project with published simulators.

## Where the prototype leaves us

The prototype (interpreted gate-level and RTL kernels under a WARPED-style Time Warp
runtime) showed that:

* Time Warp gives 1.2–2.9× on 4 threads over our own sequential kernel at RTL, and
  every parallel run is verified exactly.
* Interpretation costs 10–120× against single-threaded Verilator. Verilator's own
  multithreading is *slower* than one thread on 6 of 7 of our (small) designs,
  because it synchronizes inside every evaluation.
* Min-cut partitions with few messages still rolled back constantly. The partition
  objective, not the synchronization protocol, decided most outcomes.

## Direction

Use **Verilator as the code generator and this project as the runtime and referee**:
partition the RTL, emit each partition as its own module, verilate each one, and run
the compiled partitions as LPs under our runtime. Rejected alternatives:

* *Reaching Verilator parity with our own compile/elaborate layers*: it rebuilds
  Verilator and does not test the PDES question.
* *Modifying Verilator's scheduler first*: right destination, but weeks before the
  first measurement and a fork to maintain. Do it only after the runtime shows a win
  (phase 5).

**Success criterion:** a measured performance win over the best Verilator
configuration (1 thread or N threads) on *any* recognizable design pattern. That
favours patterns where decoupling is structural: multi-die / chiplet SoCs, multiple
clock domains, multi-core and tiled designs. Dense lockstep dataflow (systolic
arrays) is the expected worst case and serves as a control.

## Partitioning is the make-or-break problem

### What the objective must capture

Time per simulated cycle is set by the slowest partition. These properties decide
it, roughly in order of importance:

1. **Compute balance**, measured in compiled cost (Verilator cost estimates or a
   profiling run), not cell counts.
2. **Cut type.** A cut at a register boundary gives the receiver one full cycle of
   slack: conservative-friendly, and optimistic stragglers there can be absorbed. A
   combinational cut has zero slack and forces repeated evaluation within a cycle,
   which is prohibitive for compiled partitions. Treat register-only cuts as a hard
   constraint, and replicate combinational fan-in (RepCut-style) where unavoidable.
3. **Cut activity and predictability.** Quasi-static configuration and status
   signals are nearly free to cut; busy datapaths are not. Qualifiers matter: data
   while `valid` is low need not be sent.
4. **Feedback structure between partitions.** If the quotient graph is acyclic, every
   partition can run ahead of its consumers with no rollback; speed is the slowest
   stage. Feedback loops bound run-ahead by the number of register stages around the
   loop. That loop latency is the lookahead available to both conservative and
   optimistic synchronization, and a good partition makes it long.

### Design-based partitioning (first: cheap and robust)

* **Well-defined interfaces**, above all **die boundaries** in multi-chip-package
  SoCs. These are how machine boundaries were chosen in prior distributed-simulation
  practice. They allow the interface to be abstracted from the physical layer to the
  link or protocol layer (see "Abstraction at partition boundaries"), provided the
  physical interface is verified separately.
* **Clock domains.** Crossings go through synchronizers: register cuts with ≥ 2
  receiver cycles of built-in lookahead and deliberately narrow traffic. Unrelated
  clocks need virtual time in picoseconds, each domain advancing on its own edges.
  Most logic usually lives in one domain, so domains are the *top level* of a
  hierarchical partition, not the whole answer.
* **Cores, tiles, NoC routers, cache slices.** Registered, credit-based links give
  long feedback latency.
* **Protocol boundaries**: AXI / TileLink channels with register slices, credit
  links (credits bound when the receiver can need data).
* Constraints: memories stay with their ports; reset and test logic are treated as
  fixed, rarely changing signals.

### Algorithmic partitioning (under the design-based constraints)

* **Multilevel hypergraph partitioning** (Mt-KaHyPar, KaHyPar, hMETIS). A net is one
  hyperedge, so fan-out to several readers in one partition counts once (the
  connectivity metric matches message cost). Edge weight = activity × cut-type
  penalty × predictability penalty; vertex weight = compiled cost.
* **Selective replication** of combinational cones only where a cut would otherwise
  be combinational.
* **Loop-latency-aware refinement** (new): after an initial partition, compute the
  quotient graph's feedback loops and move logic to lengthen the short ones.
* **Fine compilation, coarse scheduling**: compile many small blocks (e.g. 64) and
  schedule groups of them per thread, so grouping, load balancing and migration can
  change at runtime without re-verilating.

### Topology-aware, hierarchical partitioning

Partition hierarchically to match the hardware (machines → sockets / NUMA nodes →
cores), with a different objective and synchronization at each level:

| level | cut objective | synchronization |
|---|---|---|
| between machines | very low bandwidth, very high lookahead (die boundaries, clock-domain crossings, NoC links) | conservative where the lookahead covers the link's delay (framed messages); otherwise optimistic, predicting only the messages that cross the link (prototype) |
| between cores of one machine | balance and moderate bandwidth | conservative (phases and need sets) |

An earlier version of this table had optimistic execution between cores and conservative between
machines. The December 2026 prototype found the opposite (Progress, *Optimism on gated splits*).

## Communication across boundaries

* **Sampling at the receiver's clock.** A boundary value only matters at the
  receiver's sampling edges (the principle behind the prototype's straggler
  absorption). Sending each boundary signal as seen by the receiving domain's clock
  is lossless for synchronous receivers, filters glitches, and needs no Nyquist
  margin. This generalizes "digitizing" signals at the rate of the fastest toggle.
* **Frames batched to the lookahead.** Between machines, one message per K cycles
  carrying only changed bits (bit-packed, delta / run-length encoded), with K = the
  lookahead across that cut. Message count drops ~K×; idle or `valid`-qualified buses
  compress to almost nothing.
* **Profile-driven rates**: quasi-static signals travel as "unchanged since frame N".
* **Protocol-aware value prediction** for optimism: predict "valid stays low" and
  "data unchanged"; credit counters tell when a prediction can no longer be wrong.

### Abstraction at partition boundaries

Where a boundary is a well-defined interface (e.g. a die-to-die link), the two sides
can exchange **link- or protocol-layer transactions** (flits, packets, AXI beats)
instead of pin-level signals: a transactor on each side converts between the
interface's signals and transactions. This gives:

* far smaller messages (one transaction instead of many toggling pins per cycle);
* lookahead equal to the modelled link latency, which is usually many cycles;
* a natural conservative protocol between machines.

The cost is accuracy at the physical layer, acceptable when the physical interface is
verified on its own. The runtime should support both pin-accurate and
transaction-level boundaries, so the same partition can be run both ways and the
results compared at the transaction level.

## Progress

* **Multiple clock domains** (phase 0 prerequisite). Clock inputs are found from
  flop clock pins; each clock gets a half-period ratio (`--clock-ratio`), data inputs
  change on the falling edges of the domain they feed, and Time Warp absorption uses
  each reader's own clock. Verified against Verilator and the gate-level netlist with
  uneven ratios.
* **Multi-die SoC benchmark** (`tools/gen_mdsoc.py`, `designs/rtl/mdsoc_lib.v`): D dies
  × C picorv32 cores, one clock per die, die-to-die channels (async FIFO → serializer
  → L-stage link → deserializer → async FIFO) on a link clock; `--mbox-bits` sets how
  much traffic crosses the dies. Built as `mdsoc_2x2`, `mdsoc_2x4`, `mdsoc_4x2`.
* **Partition analysis** (phase 1): RTL netlists carry instance paths and net names;
  `hdlpdes graph` exports the design graph with an activity profile;
  `tools/partan.py` runs partitioners (hierarchy, clock domain, METIS, hdlpdes's own)
  and reports balance, cut types, traffic, inter-partition loop latency and
  combinational paths through partitions, plus an uncalibrated cost model and
  optional measured runs. First result (mdsoc_2x2, k = 2): the die boundary cuts 5
  nets with an 8-cycle minimum feedback latency; METIS and activity-weighted
  multilevel cut through combinational paths and create zero-latency loops.

* **Compiled partitions, first win** (phase 2/3 on the multi-die SoC,
  `tools/split_run.py`). The die-to-die channel is split at the last stage of its link
  pipeline; each partition is one die plus the TX half of its outgoing link and the RX
  half of its incoming one, compiled once by Verilator and instantiated per die. The
  TX side owns the pipeline, so after a link edge it knows the next LAT lane values
  the receiver will sample: the runtime runs windows of LAT link cycles and exchanges
  one frame per window per link. Exact (matches monolithic Verilator cycle by cycle,
  including uneven clocks and heavy traffic), never rolls back. On mdsoc_4x2, 4 threads
  reach 5.0–5.7× single-threaded Verilator with equal clocks and 3.8–4.3× with die
  clocks at 4:5:6:7 (load imbalance), while Verilator's own 2/4-thread modes reach at
  most 1.18× and drop to 0.28× with uneven clocks. About 1.45× of the gain is
  per-partition compilation alone (one die's code shared by all dies: ~25× fewer L1
  i-cache misses than Verilator's fully inlined model, which `--inline-mult 1` only
  improves by ~8%); the rest is parallel scaling (≈1.95× on 2 threads, 3.4–3.9× on 4).
  Link latency from 2 to 32 cycles makes little difference on shared memory: a window
  exchange costs far less than a window of compute, so lookahead will matter between
  machines (phase 4), not within one.

* **Generic split** (`tools/gsplit.py`): any partition file (partan, hdlpdes) becomes
  one Verilator model per partition under a generic conservative runtime. Steps:
  - *RTL flow.* The partition is snapped to module instances: the coarsest instances
    lying in one partition are compiled from the original Verilog; only the logic
    above them (glue) is flattened. A partition that splits a leaf module falls back
    to the *netlist flow* (yosys word-level cells, exact but compiled from a flat
    netlist).
  - *Cut at registers.* Combinational glue moves to the partitions of the registers it
    feeds and is replicated (RepCut-style) when it feeds several; memories go with
    their readers. Each boundary output's support (clocks of the flops in its fan-in,
    primary inputs, reset) is computed through the unit hierarchy; a remaining
    combinational path through a partition is rejected.
  - *Runtime.* One channel per partition pair; the sender publishes at every time its
    outputs to that receiver can change, with the next such time as horizon
    (Chandy-Misra-Bryant with clock-derived lookahead). Structurally identical
    partitions share one compiled model; boundary values and input changes share the
    clock-edge eval.
  - Every run is checked cycle by cycle against monolithic Verilator.
* **Partitioning results with compiled partitions** (`tools/gsplit_suite.sh`,
  results/split/gsplit.jsonl), 4 threads, vs single-threaded Verilator:
  - multi-die SoC, die boundary 4.1×, METIS 5.0× (equal clocks); with die clocks at
    4:5:6:7 the die boundary drops to 2.4× (sync at every edge, imbalance);
  - unbalanced dies (1,1,2,4 cores): die-only partition 2.2× (imbalance 1.94), partan's
    refined partition splitting the big die 3.3×: **balance beats cut size**;
  - cuts inside dies (core per partition, replicated die glue) 2.2×; 4-core ring
    (picorv32_mc4) 2.7–3.2×;
  - systolic16, row bands 3.6× (Verilator's own best 1.7×), METIS 0.7×: on a lockstep
    dataflow design, *which* cut matters more than anything;
  - clock-domain partitions are the weakest (1.3–2.1×): one partition is the nearly
    idle link domain.
  - Rejected (combinational paths through a partition left after the netlist
    fallback, which does not replicate yet): hdlpdes multilevel on three designs.
  - *Netlist-flow cost.* One partition through the netlist flow runs 0.24× Verilator
    on picorv32-based designs and 0.04× on crc_bank (bit-level loops), but 1.06× on
    systolic16. Splitting inside modules needs RTL-preserving extraction, not
    re-synthesized netlists; the RTL flow costs nothing (1.00–1.17×).
  - Lookahead is the next lever: the generic runtime syncs at every relevant edge
    (4–16 messages/cycle) where the hand-built link split (above) syncs once per link
    latency and reaches 5.6×.
* **Scaling to a real SoC: instance-level partitioning** (2026-11-21). The cell-level
  pipeline (hdlpdes netlist, flattening, partan) does not scale and the netlist
  fallback distorts both speed and cost; it is frozen (kept, experimental, out of
  headline results). The new path works on module instances only:
  - *Design*: pre-generated multicore Rocket Chip (LiteX configs, 4 and 8 tiles, 8.7–9.9
    MB of Verilog, `designs/third_party/rocket/fetch.sh`) with a synthesizable harness
    (`tools/gen_rocket.py`: AXI memory with a per-hart workload, MMIO boot stub and
    sink), so clock and reset are its only inputs. Monolithic Verilator: 39k (4 tiles)
    and 18.7k (8 tiles) cycles/s on one thread, **2.03× / 2.47× with its own 4
    threads** — on designs of this size Verilator's multithreading does scale.
  - *`inst:` partitions in gsplit*: a partition names instances; other instances are
    placed with their nearest neighbours, only ancestors are flattened. Feedthrough
    outputs (clock and reset distribution through wrapper modules) are bypassed.
  - *Combinational paths through partitions are now runnable* unless they form a cycle.
    TileLink/AXI crossbars are combinational between ports (valid → arbitration →
    ready), so any cut through an interconnect creates them. Channels are per (sender,
    receiver, combinational depth); a partition publishes depth-d channels in phase d
    of the time step, after its inputs of smaller depth arrived. Port-level
    dependencies are exact; per-pair channels gave false cycles.
  - *Cost providers are pluggable* (`tools/costs.py`): `static` (yosys cells), `vprof`
    (Verilator `--prof-cfuncs` + gprof, per source line → module → instance) and `fb`
    (profile-guided: base costs rescaled by measured partition costs from
    `tools/gsplit.py profile`, which records per-partition eval TSC cycles).
  - *`tools/ipart.py`*: frontier of instances (expand only heavy thin wrappers),
    port-level graph with combinational port-to-port paths, comb-cycle clusters kept
    together, cut weights that penalise bits on combinational paths, preclusters as
    seeds, balance pass, weighted-cut refinement.
  - **Findings.**
    1. *Static cost is badly wrong on real designs*: the Rocket uncore is ~38% by cells,
       ~52% by vprof, and measured ~2× vprof's estimate once partitioned (TLToAXI4 alone
       is 12–19%).
    2. *A partition's cost is (evals per cycle) × (eval cost)*, and Verilator's eval
       after an input-only change costs nearly as much as a clock edge. Splitting
       tiles internally gave 4–7 evals/cycle per partition and 3× the total work. Good
       cuts are where neither side has a combinational path through the port (tile
       boundaries: TileLink buffers).
    3. *One-thread split runs are not a cost measure*: four models on one core evict
       each other (tile 13.5k vs 8.9k TSC cycles/cycle alone; 256 KB L2 per core).
    4. *Costs are not additive*: the same instance costs differently with different
       partition-mates (they change the number of combinational phases). Profile-
       guided repartitioning therefore oscillates (67k–87k cycles/s on successive
       iterations) instead of converging; it works as a measured search, not a model.
  - **Results** (4 threads, `results/scale/rocket.jsonl`, all exact vs monolithic):
    4 tiles 83.7k cycles/s = 2.12× Verilator 1T vs Verilator 4T 2.03×; 8 tiles 44.7k =
    2.39× vs 2.47×. Parity with Verilator's own threading, not yet a win. Per cycle, the
    partitions' summed eval cost is ~1.1–1.2× monolithic, the critical partition is
    ~25% above the mean, and combinational phases serialise part of each cycle.
  - Lookahead is *not* the lever on this design: per-cycle compute (~7 µs) dwarfs the
    sync cost, and the interconnect's channels have zero lookahead anyway. The levers
    are eval multiplicity (replicate interconnect combinational logic into receivers
    instead of phases; skip no-op falling-edge evals) and a cost model that is not
    additive (eval count × eval cost per partition, learned from measurements).

* **Eval multiplicity on Rocket: combinational duplication vs change-driven phases**
  (2026-11-21). Profiling split falling-edge evals out of edge evals: they cost ~300 TSC
  cycles when nothing is pending, so skipping them is not a lever. Combinational phases
  were (~25% of the critical partition).
  - *Duplication* (`gsplit --expand-comb [--dup-max PCT]`, opt-in): find the unit
    instances on a combinational path between partition boundaries; expand thin
    wrappers (own logic ≤ 10% of subtree) into glue, duplicate other instances whole
    (compiled from source, state included: every copy sees the same inputs) into every
    partition reading them, iterate. `replicate()` now computes sinks over strongly
    connected components (unit-level cycles such as xbar → atomics → xbar without a
    port-level loop left copies missing). All variants exact. Results on rocket_s4
    `ip_fb6`, 4 threads: flattening leaves into glue 46k cycles/s (Verilator runs the
    flat netlist slowly and 2,762 cells were copied); whole-unit duplication with
    dup-max 1% / 2% / 4%: 91k / 88k / 47k. Removing the last phases means copying the
    system-bus xbar and TLToAXI4 into every partition, and the uncore is expensive
    (finding 1). **Duplication loses on this design.**
  - *Change-driven phases* (default): a received message marks the partition pending
    only if it changes an input's value. Most combinational channels carry the same
    ready/valid values most cycles, so phase evals all but vanish (critical partition
    3.0 → 2.06 evals/cycle) without copying anything.
  - **Results** (`results/scale/rocket_dup.jsonl`, exact vs monolithic, same session):
    rocket_s4 109.1k cycles/s at 4 threads = 2.89× Verilator 1T, **1.38× Verilator
    4T** (79.2k); rocket_s8 59.9k = 3.14×, **1.29× Verilator 4T** (46.3k). First win
    over Verilator's own threading on a real SoC. One-thread split runs remain ~0.7×
    (cache interference, finding 3).
  - Implication for cost models: a partition's eval count depends on how often its
    boundary *values* change, not on the static presence of combinational paths, so
    activity belongs in the cost model.

* **Optimism feasibility and a first measured cost model** (2026-11-22, provisional:
  the cost model is not to be settled before a real clock-domain partitioning run).
  `gsplit profile` now also reports per partition: idle time, model state size and the
  cost of copying it (a checkpoint), and per input channel the fraction of messages
  that change a value. `tools/costdata.py` profiles many partitions into
  `results/cost/<design>.jsonl`; `tools/costmodel.py` fits and judges models on them.
  - *Optimism on Rocket* (best split, 4 threads): boundary inputs change in 0.6–2% of
    messages, so "inputs unchanged" speculation would almost always be right; model
    state is 12–66 KiB and a full copy costs 0.7–8k TSC cycles against 17–23k of eval
    per cycle. But the critical partition is idle only ~5% of each cycle: the run is
    bound by its compute, not by synchronisation, so optimism could gain at most ~5%
    here. It needs lookahead-poor settings (clock-domain crossings, links between
    machines) to pay off. Every partition also spends ~5k + 0.6k per kbit of input TSC
    cycles per cycle in the runtime (publish / apply / stepping): 13–15%, a target of
    its own (e.g. payload-free messages when nothing changed).
  - *Data*: 27 partitions of rocket_s4 (14 earlier ones, 14 random perturbations of
    the best) and 4 of rocket_s8. Measured spread on rocket_s4: 63k–114k cycles/s;
    a random perturbation (`pert1_2`, 113.8k instrumented) beat the profile-guided best.
  - *Models* (per-partition eval time; time per cycle = max over partitions of eval +
    overhead), leave-one-run-out on rocket_s4 / trained on rocket_s4, tested on rocket_s8:

    | model | busy error | rank ρ of runs | busy error s4→s8 |
    |---|---|---|---|
    | vprof (additive) | 22% | 0.43 | 12% |
    | + measured eval count | 23% | 0.43 | 12% |
    | + code beyond L2 | 15% | 0.77 | 28% |
    | per-module-type learned | 17% | 0.70 | 25% |

    Code footprint explains much of rocket_s4's non-additivity but does not transfer:
    in rocket_s8 two tiles share one copy of the code and cost per vprof unit does not
    grow with code size. Eval count adds nothing once phases are change-driven (≈2
    evals per cycle everywhere). Ranking within a design is only moderately good
    (ρ ≈ 0.8 at best) and the s8 test set (4 runs) is too small to rank. Open: price
    instances by measurement in isolation, separate code sharing from code size, and
    activity as an input once eval counts vary (multi-clock).

* **Runtime overhead: Verilator's input region, skipped falling edges** (2026-11-22).
  Verilator runs a model's whole input-combinational region (`ico`) on every
  `eval()` (it triggers on the first iteration, not on which inputs changed), so a
  falling-edge eval that changes nothing still cost 3.5–4.8k TSC cycles in partitions
  whose interconnect logic reads boundary inputs. A partition now skips the falling-edge
  eval when no input changed, nothing in it is falling-edge sensitive, no output
  changes at a falling edge, and every edge trigger in the generated model is a clock
  port or a partition net that does not depend combinationally on a clock (checked
  against Verilator's header and a clock-taint pass over the partition netlist); it
  only updates the clocks' previous values (`__Vtrigprevexpr`). Also: messages flag
  "unchanged" so receivers skip applying them; consumers poll a channel only when the
  lookahead does not already cover the step and store their position only when it
  moves; producers cache the consumer position. All exact (Rocket, the multi-clock
  mdsoc splits, the regression suite).
  - rocket_s4 (best partition, `pert1_2`): **125.4k cycles/s at 4 threads, 1.57×
    Verilator 4T** (80.1k); rocket_s8 (`ip_fb1`): 62.3k, 1.32× (47.1k). rocket_s8 is
    now limited by balance (partitions 30k–42k TSC per cycle).

* **Overnight measured search, rollback validated, cost model on ~290 runs**
  (2026-11-22, cost model provisional).
  - *Measured local search* (`tools/search.py`: move instances out of the busiest
    partition, random moves and swaps; accept only gains confirmed by a second
    measurement): ~150 candidates per design. The accepted "improvements"
    (rocket_s4 128k, rocket_s8 64k instrumented) did not survive a proper benchmark
    (123.8k and 59.6k vs 125.4k and 62.3k for the previous best): the measurement
    noise (±4–5%) is as large as what local moves gain around a good partition.
    Headline unchanged: **1.57× (4 tiles) and 1.32× (8 tiles) over Verilator 4T**.
  - *Rollback works*: `HDLPDES_CKPT_TEST=N` makes every partition save its model state
    every N cycles, run three real clock cycles, and restore. Rocket and the
    regression suite stay exact; the control without restore mismatches in 29,856 of
    30,000 cycles. Copying a Verilator model's root object is a complete checkpoint.
  - *Cost models* (139 rocket_s4 + 148 rocket_s8 runs, current runtime):

    | model | busy err s4 / s8 (CV) | rank ρ s4 / s8 | busy err s4→s8 / s8→s4 | wall err s4→s8 |
    |---|---|---|---|---|
    | vprof (additive) | 12% / 10% | 0.57 / 0.55 | 11% / 19% | 16% |
    | + code beyond L2 | 12% / 10% | 0.61 / 0.65 | 11% / 15% | 7% |
    | per-module-type learned | 5% / 7% | 0.52 / 0.41 | 30% / 49% | 25% |

    Ceiling: even the measured per-partition eval times, put through max(eval +
    overhead), rank runs only at ρ 0.77 / 0.84 (wall error 3–4%): dynamic coupling
    between partitions is outside this model structure. Learned per-type costs
    overfit a design; the code-footprint term is the one non-additive term that
    transfers. The runtime overhead term differs per design (3.6k vs 5.7k TSC base).

* **Optimism headroom with several clocks (synthetic)** (2026-11-22). mdsoc_4x2
  partitioned at its clock domains, 4 threads: with equal clocks the critical partition
  idles ~1.5% of a cycle; with ratios 2:3:5:4 (link 1) it idles ~14% (1.45k of ~10.5k
  TSC), and the runtime overhead is ~3.7k against ~5k of eval. Rough model of
  optimism ("inputs unchanged", run ahead D cycles, checkpoint every N): it removes
  idle time and most per-cycle message traffic, but each real input change costs
  ~D/2 cycles of re-execution. On Rocket some input of a partition changes in ~6% of
  cycles (1–2% per channel × ~5 channels), so at D = 4 re-execution (~12%) eats most of
  the gain; optimism pays where changes per receiver are rarer than ~1/D, i.e. clock-
  domain crossings and links with sparse traffic, not a busy interconnect. A real
  clock-domain partitioned design is needed to settle this (and the cost model).

* **Clocks made inside the design** (2026-11-23). Partitions may now be clocked by
  derived clocks: dividers (also cascaded), latch-based clock gates, a DFS divider whose
  divisor changes at run time, and a clock mux whose select changes at run time. These
  clocks may cross partition boundaries, and so may the reset synchronizers on them. Test
  design: `clksoc` (tools/gen_clksoc.py), 4 picorv32 dies on gated main, gated ÷2, DFS
  and muxed (÷2 / always-on) clocks, with async links and unsynchronized same-root
  crossings.
  - *Semantics.* Within a time step Verilator orders events by iteration: flops on a
    divided clock update one iteration after the flops that make it and see their new
    values. A latch-based gate keeps its clock's iteration; a glitchy gate or mux can fire
    in either. (All checked on small designs.) So every boundary value gets a phase
    (level, combinational depth): level −1 for gated copies of a primary clock, 0 for
    flops on primary clocks, L+1 for flops on a clock that changes at level L. A
    partition runs a step's phases in order. Before evaluating flops clocked by an input
    of level L, at phase (L+1, 0), it applies that step's messages of every lower phase.
    This is still conservative CMB, with phases as sub-timestamps.
  - *Clock analysis.* Clock nets are traced through buffers, inverters, instance ports
    and latch gates (a gated clock follows its clock's edges) to the primary clocks, with
    the number of iterations behind them.
  - *Three transformations keep a partition's Verilator model from running logic of
    different levels in one eval():*
    - *Loopback:* a clock a partition makes for its own logic is cut at the nearest
      net that changes at a single level and fed back through a channel to the
      partition itself.
    - *Expansion:* a clock manager that clocks its own registers with its divided
      clocks is expanded so the cut can be made.
    - *Duplication:* a flop-free clock mux whose output changes at several levels is
      duplicated into the partitions that use it.
  - *Bugs found on the way:*
    - primary-input changes merged into an eval in which another clock's rising edge
      fires flops (inputs must change after the edge);
    - a gated clock applied in the eval that settles outputs before recording.
  - *Exact:* every check matches monolithic Verilator cycle for cycle:
    - 3 fixed partitions × clock ratios (clk:aon 1:7, 3:2, 2:3);
    - 54 random instance partitions (2–5 parts);
    - the regression list (mdsoc, picorv32_mc4, systolic16) and rocket_s4.
    - Rocket's speed is unchanged (125.6k cycles/s).
  - *Speed* (clksoc_c8, 8 cores per die, split at the clock domains, 4 threads): 134k
    cycles/s against Verilator 97.6k (1 thread), 104k (2 threads), 83k (4 threads), so
    1.29× over Verilator's best. Busy time per partition: die0 (gated main clock) 9.8k,
    the others 3.5–7.4k TSC per cycle, with ~22k TSC per cycle wall time. Partitions with
    derived clock inputs cannot skip falling-edge evals and evaluate 2.8–3.5 times per
    cycle.
  - *Not handled:* asynchronous clocks that are not derived from the primary ones (all
    clocks here change only at primary edges), and a flop-based clock mux crossing a
    boundary (only flop-free ones are duplicated). Nothing checks statically that
    local logic on a clock derived inside a unit (one too small to expand) does not
    sample a lower-level input; xcheck catches it.

* **OpenTitan Earl Grey** (2026-11-25). The first real multi-clock SoC: Earl Grey at
  release `Earlgrey-PROD-M6`, from OpenTitan's own Verilator chip top (clock and AST
  models bypassed to one input clock; clkmgr makes main, io, io÷2, io÷4, usb and aon,
  with root and per-block clock gates). `tools/gen_ot.py` fetches it (fusesoc for the
  file list, sv2v for yosys) and builds the boot images.
  - *Workload.* Our own ROM program (`designs/ot/sw`, not OpenTitan's ROM): an
    insertion-sort kernel in main SRAM, SHA-256 on HMAC, rv_timer, a GPIO counter and
    UART output. OTP in life-cycle RMA, so the ROM digest check is skipped and the CPU
    runs. It boots and prints in ~110k cycles.
  - *Memory, measured on the 16 GB machine:*
    - monolithic Verilator build: 1.9 GB peak, 9.5 min;
    - yosys elaboration: 2 GB;
    - gsplit: 6.5 GB (several copies of a 500 MB JSON; 3 GB since 2026-12-24, see the
      note on rounds below);
    - partition builds: ~2 GB each.

    The earlier 3–9 GB projection for Verilator was pessimistic.
  - *Benchmark configuration* (applied to the RTL both sides simulate):
    - every `prim_clock_mux2` passes its functional input;
    - the AST's sim-only io ÷2 path is removed.

    These muxes (scan, external-clock bypass, divider step-down) have flop selects.
    Every clock below them could change at two Verilator iteration levels depending on
    the select's value at run time. A conservative schedule can't place that, and
    neither copying nor a dynamic phase can fix it: one eval() settles all levels. The
    workload never uses those modes. The original-SV and sv2v builds give the same
    output.
  - *Splitter changes:*
    - support through an instance is traced per bit when it matters (a clock taken
      from a struct of clocks), and clock traces name input-port bits (`port#i`);
    - clock bits get their own boundary ports;
    - a clock's level ignores asynchronous resets;
    - data reached only through an asynchronous reset is reset-class: it crosses
      partitions but sets no phase, like the primary reset. A reset assertion after
      power-on would reach readers one cycle late; none happens here.
    - Before this, every flop with a reset from rstmgr made its outputs phase (2,1),
      and level-1 readers (io÷2/÷4 logic) sampled stale values (3,648 mismatching
      cycles from cycle 53,590).
    - A gated copy of a clock input may be published, and that clock's flops run,
      before the clock's own phase when no other input arrives in between.
    - Partition builds are cached per command and source, and retried with
      `-fno-gate` after a Verilator 5.032 internal error (V3Gate) on one partition.
    - The expansion/duplication rounds are cached (`rounds.json`); each round
      re-elaborates the whole design (~3.5 min). Since 2026-12-24 it does not: the
      modules of the units stay the same from round to round, so they go through Yosys
      once, and what the analysis finds out about their ports is kept. All eight rounds
      of x4cp together take 3.5 min.
  - *Exact:* the 4-way clock-domain split (`designs/specs/ot_eg_dom4.json`: CPU and
    memories / crypto / peripherals / clock-reset-power-AON) matches monolithic
    Verilator for all 150,000 cycles at 1 and 4 threads. The regression list and
    rocket_s4 still match.
  - *Speed:* the split loses (cycles/s):

    | | 1 thread | 2 threads | 4 threads |
    |---|---|---|---|
    | Verilator | 2,229 | 3,451 | 4,888 |
    | Split | 1,408 | 2,293 | 2,279 |

    Unlike Rocket and clksoc, Verilator's own threads scale here (2.19×). The split does
    1.7× the monolithic work in total (busy TSC per cycle: p1 crypto 972k, p2
    peripherals 718k, p0 CPU 427k, p3 clocks/AON 117k; monolithic ~1.3M). Each
    partition gets its gated clocks as channel inputs and evaluates ~3 times per cycle,
    and every eval pays Verilator's input-change logic over thousands of boundary bits.
    Even a perfectly balanced 4-way split at this overhead would only tie Verilator.
    The cost model stays provisional: this is the data it was waiting for.
  - *Follow-up: local clock gates and balanced partitions* (same day). All exact for
    150,000 cycles. Numbers are medians of 3 runs of 100k cycles, under an exclusive
    `computeq` lease on a quiet machine:

    | | cycles/s |
    |---|---|
    | Verilator, 1 / 2 / 4 threads | 2,205 / 3,382 / 4,785 |
    | Clock-domain 4-way, gates local | 2,777 (was 2,279) |
    | Cost-balanced 4-way (`ot_eg_bal4b`) | 2,706 |
    | Crypto / rest, 2 Verilator threads each | **3,960** (0.83× Verilator's best) |

    - *Local gates:* a gated copy of a primary clock crossing a boundary now has its
      gates, buffers and clock muxes duplicated into each user (only the enables cross,
      as data). Partitions then evaluate on their own clock edges, not on clock
      messages.
    - *Monolithic per-module profile* (`tools/costs.py --cost vprof`): OTBN 19%, KMAC
      11%, entropy_src 11% (KMAC's and entropy_src's masked Keccak cores alone 16%),
      Ibex 10%, AES 6%, flash 4.5%, alert handler 3.6%. Crypto, about half, runs every
      cycle whether used or not.
    - *Balancing by that profile fails for structural reasons.* A TL-UL device's
      `a_ready` is combinational in its request (`~(outstanding | a_valid & busy)`).
      Any device in a different partition from its crossbar makes its partition
      re-evaluate in a combinational phase, and every such eval pays the whole
      partition's input logic. In `bal4b` the peripheral partition spent 480k of 850k
      TSC per cycle in combinational phases. With `xbar_peri` beside its devices
      instead, the `xbar_peri`–`xbar_main` path is combinational too.
    - *Boundary support is per port, so one combinational bit makes the whole bus
      combinational* (bit 0 of a 66-bit response).
    - *`--expand-comb`* expanded 67 instances and copied 74; the analysis then ran for
      over an hour on the inflated design and was stopped.
    - *What works best is a coarse cut plus Verilator's own threads*
      (`HDLPDES_VTHREADS=2`): crypto, whose TL ports are cheap to re-evaluate, against
      everything else.
  - *Follow-up: per-bit boundary support, coarse cuts with Verilator threads* (same
    day). All exact for 150,000 cycles; rocket_s4 and the regression list still match
    (rocket_s4 `pert1_2` went from 123.8k to 131.0k cycles/s at 4 threads, from the narrower channels).
    Exclusive `computeq` lease, medians of 3 runs of 100k cycles; the two blocks are
    separate sessions (Verilator 4T varied 4,770–4,960 between them):

    | | cycles/s | vs Verilator 4T |
    |---|---|---|
    | Verilator 4T | 4,771 | |
    | Clock-domain 4-way | 2,690 | 0.56× |
    | Cost-balanced 4-way (`ot_eg_bal4b`) | 2,816 | 0.59× |
    | Crypto / rest, 2 Verilator threads each (`ot_eg_cry2`) | 4,292 | 0.90× |
    | Verilator 4T | 4,960 | |
    | `ot_eg_cry2` | 4,248 | 0.86× |
    | OTBN+AES+HMAC / KMAC+entropy+CSRNG+EDN+keymgr / rest, 1+1+2 threads (`ot_eg_cry3`) | **4,608** | **0.93×** |

    - *Per-bit boundary support.* A port's support is now the union of its bits'
      supports, traced per bit through unit instances. A memoized per-net trace makes
      this cheap: Tarjan components over (net, reset class), so latch loops share one
      set. Ports whose bits would get different phases are split into separate boundary
      ports (`isolate(split=…)`, cached in `rounds.json`). In `bal4b` the peripheral →
      crossbar combinational channel shrank from 2,941 to 375 bits, and peripheral →
      CPU from 194 to 1. The whole analysis now takes 3 min instead of ~30 min per
      round; JSON writes use `json.dumps`, which runs the C encoder.
    - *What stays combinational is real.* KMAC's 2,313-bit `app_o` follows the
      requesters (ready) and lc_ctrl's escalation (digest) in the same cycle, across
      keymgr ↔ KMAC ↔ lc_ctrl. It changes rarely, so receivers seldom re-evaluate.
    - *Second evals within a cycle.* Profiling bal4b after the split: the peripheral
      partition's extra evals are now mostly its io÷2/÷4/aon loopback clocks, not
      TL-UL paths (4.2 evals per cycle; Verilator runs the whole input-dependent region
      on every eval). A loopback can be dropped when nothing on its clock samples a
      value that changes earlier in the time step (`_loops_unneeded`). Clocks of one
      partition that sample each other must stay together: a dropped clock's logic
      updates in the edge eval, before a kept one's. On Earl Grey every loopback is
      needed (alert_handler on io÷4 samples EDN, lc_ctrl samples KMAC, xbar_main's
      async FIFOs sample HMAC). On clksoc mix3, an incomplete check (it stopped at clock
      muxes) dropped two and the regression caught it.
    - *Falling-edge evals* cost ~10% per partition. They can't be skipped: the gated
      clocks copied into each partition need the falling edge to detect the next rising
      one.
    - *Coarse cuts with threads.* `HDLPDES_VTHREADS` takes a per-partition list
      (`1,1,2`). In cry3 the remaining bottleneck is the 2-thread rest partition (569k
      TSC per cycle, against 364k and 453k for the crypto ones). Moving `flash_ctrl`
      to the lightest partition made it slower.
  - *Follow-up: same-step samplers and the per-cycle chain* (2026-11-26). All exact for
    150,000 cycles. Exclusive `computeq` lease, one session, medians of 5 runs of 100k
    cycles:

    | | cycles/s | vs Verilator 4T |
    |---|---|---|
    | Verilator 4T | 4,878 | |
    | `ot_eg_cry3` (1+1+2 threads) | 4,504 | 0.92× |
    | `ot_eg_cry3c`, loopbacks dropped | 4,425 | 0.91× |
    | `ot_eg_cry3c`, loopbacks kept | 4,606 | 0.94× |
    | `ot_eg_cry4r`, loopbacks dropped | 4,229 | 0.87× |
    | **`ot_eg_cry4r`, loopbacks kept** (1+1+2+1 threads on 3 runtime threads) | **4,745** | **0.97×** |

    `cry3c`: OTBN, HMAC, alert_handler, lc_ctrl, otp_ctrl / KMAC, AES, CSRNG, EDN1,
    keymgr / the rest with EDN0 and entropy_src. `cry4r`: the same, with alert_handler,
    lc_ctrl and otp_ctrl in a fourth partition that shares OTBN's runtime thread.
    The cry3c and cry4r rows ran with deferred inputs on (below). Earlier sessions measured cry3c at 0.99× once; between sessions Verilator 4T varies
    by ~4%, so only same-session numbers are compared.
    - *Same-step samplers.* A flop on a derived clock of level L samples the new values
      of flops of levels ≤ L in the same time step (Verilator's iteration order). When
      such a source is in another partition, the sampler's partition must evaluate
      again after the source's edge messages. If the partition also derives that clock,
      every interacting derived clock moves into the later eval (loopbacks). On Earl Grey
      the rest partition's extra evals came from four units: alert_handler (alert
      receivers of every IP), lc_ctrl (OTBN's RMA ack), otp_ctrl (EDN0) and AST
      (entropy_src). The other 43 such samplers (peripherals reading their crossbar,
      pwrmgr/pinmux/rstmgr reading the CPU, flash, ROM, SPI, USB) are local to the rest
      partition and constrain the cut. `tools/cdcmap.py` lists them from unit summaries
      alone (5 minutes, no partition); the full analysis found them one blocker at a time
      (15–35 minutes each).
    - *Loopback check.* Per unit, only the inputs sampled on the clock ports a looped-back
      clock reaches (`_ckdata`: flop data, enables and asynchronous pins, memory write
      and clocked read ports, through submodules). Reads of another looped-back signal
      are resolved by fixpoint: the JTAG TAP's TCK, TMS and TDI share a looped-back
      select, and each loop kept the other. Logic on derived clocks from other
      partitions counts as kept in the conflict check: it too updates in a later eval
      (clksoc mix3 caught both omissions).
    - *Clock-carrying ports get their own channels.* Data at the same phase as a clock
      bit (io÷4 TL-UL beside lc_ctrl's TCK) made a combinational output appear to depend
      on a clock input. The runtime rejected `cry3c` until the channels were separated.
    - *Deferred inputs (opt-in).* An input that changes only at rising edges and reaches no latch,
      no clock and no output that changes at a falling edge is applied just before the
      next rising edge's eval, so falling-edge evals no longer wait for it. This is exact,
      since Verilator settles input changes before the edge in the same eval. On Earl
      Grey it is neutral: the wait moves to the next rising edge, because the main-clock
      flops sample the receivers' outputs there. On rocket_s4 it is ~1% slower
      (127.5k vs 129.2k cycles/s, medians of 5), so it is opt-in (`HDLPDES_DEFER=1`).
    - *The cycle is a chain, not the busiest partition.* With loopbacks dropped,
      `cry3c`'s rest partition took 2.00 evals per cycle (from 3.16) and 508k TSC busy
      (from 552k), yet ran slower. Its edge eval grew to 449k with the derived-clock work
      in it, and the receivers' io÷4 eval (177k) waits for that edge eval; the cycle is
      then ≥ 449k + 177k ≈ 626k (measured 634k). Kept loopbacks run that work in a later
      eval, in parallel with the receivers. Splitting the receivers into a small partition
      (`cry4r`) shortened their eval, which only pays off with loopbacks kept.
      `HDLPDES_ALL_LOOPBACKS=1` keeps them. Pruning should be decided by the schedule,
      not applied unconditionally.
    - *What this means for the cost model.* Work is additive and predictable: an edge
      eval costs 0.8–1.05 × the monolithic profile share at 1 thread and 0.57–0.61 at 2
      (Verilator's own threads give 1.6×). The rest depends on structure:
      - Each extra eval costs a fixed 40–180k TSC (input and trigger logic, more in
        partitions holding OTBN or the clock managers), plus the derived-clock work it
        carries.
      - The number of evals is structural: same-step samplers that cross partitions,
        derived clocks from other partitions, and combinational paths that are
        actually active.
      - Wall time is the critical path through the cycle's eval graph. Max busy per
        partition underestimates it by 9–20% on all seven measured splits. A replay of
        the graph with measured per-eval costs is within ±10%, but still misorders
        candidates that are within 10% of each other.
      So a model can reject structurally bad splits (bal4b), but choosing among good
      ones needs a build and a measurement. With seeded expansion rounds
      (`HDLPDES_SEED_FROM`) a build takes ~15–40 minutes instead of ~70.
    - *What it means for partitioning.* Guess-and-check found the candidates, but the
      rules are general:
      1. compute unit summaries once per design: work (monolithic profile),
         combinational links, same-step samplers (`cdcmap`);
      2. place every same-step sampler with its sources, or gather the crossing ones
         in a small partition that pays the re-eval;
      3. keep clock/reset managers with the units they sample;
      4. balance the remaining work with Verilator threads per partition;
      5. rank candidates by their eval chain;
      6. build and measure the best few.

      `tools/autopart.py` implements steps 1–5 with the busy + chain model. Unconstrained,
      it still proposes bal4b-like splits, because it can't tell an active
      crossbar↔device path from an idle one. The next input it needs is per-port
      activity from one monolithic run (toggle counts at unit ports).
  - *Follow-up: need sets, parity passed, rules-based candidates* (2026-11-26, later).
    Exclusive lease, quiet machine (1% unmanaged CPU), 7 interleaved run pairs of 100k
    cycles, medians:

    | | cycles/s | vs Verilator 4T |
    |---|---|---|
    | Verilator 4T | 4,789 | |
    | **`ot_eg_cry3c`, loopbacks kept, need sets** (1+1+2 threads) | **5,042** | **1.05×** |

    In an earlier quiet session (5 runs each), `ot_eg_cry4r` (loopbacks kept) went from
    4,775 to 4,994 cycles/s with need sets: 0.99× to 1.03× against Verilator's 4,832.
    Both are exact for 150,000 cycles, and the regression list passes. With need sets,
    loopbacks dropped is still slower (cry4r 0.98× in the same session where kept gives
    1.04×).
    - *Need sets.* An eval at a clock-input or loopback phase used to wait for every input
      below its phase, so the rest partition's derived-clock eval waited for the crypto
      partitions' whole edge evals even though nothing on its derived clocks samples
      them. Now it waits only for: the input channels in the combinational fan-in of
      what its clocked logic samples (per-unit sampled ports, `_ckdata`); its clock
      channels; and the fan-in of the outputs and latches of that phase. The rest are
      applied before the next eval that needs them (`HDLPDES_FULL_NEED=1` restores the
      old rule). This decoupling is what put the split ahead. Partitions now wait only
      on real same-step dependencies, so the chain model only needs those.
    - *Loopbacks are kept by default*; pruning is opt-in (`HDLPDES_PRUNE_LOOPBACKS=1`).
      Dropping moves derived-clock work into the edge eval that other partitions wait
      for, and every Earl Grey comparison ran faster with them kept. The regression
      list no longer exercises pruning.
    - *Port activity* (`tools/activity.py`): a monolithic build traced to unit depth,
      its VCD streamed through a FIFO during three 3k-cycle windows. 1,197 unit ports.
      The 100k-cycle benchmark is mostly boot: CPU↔crossbar↔ROM fetches (67% of
      cycles), SRAM (13–20%), ROM→KMAC digest (41%), so KMAC's `app_o` changes in
      17% of cycles. Every peripheral and crypto TL port is idle. This is why crypto
      cuts with combinational TL paths were cheap, and why a different workload could
      reorder the candidates.
    - *Rules-based candidates* (`tools/autopart.py --rules`):
      1. Each same-step sampler joins its sources, cheapest merge first, unless the
         group would exceed 52% of the work; then it becomes a receiver.
      2. Links active in more than 2% of cycles join, under the same cap.
      3. The groups, with the receivers as one more group, are packed by local search
         on the model for each thread configuration.

      On Earl Grey this produces 9 groups and the receivers alert_handler and lc_ctrl:
      a 50.6% group (CPU, crossbars, clock/reset/power managers, peripherals,
      entropy_src, EDN0, otp_ctrl), OTBN, KMAC+keymgr (an active link), AES and small
      groups. The top candidate is essentially `cry3c` (OTBN with the receivers; KMAC,
      AES, keymgr, HMAC; the rest on 2 threads), found without guessing
      (`ot_eg_auto1`). It is exact, but runs at 0.91× in the same session where cry3c
      gives 1.00×. The groups are the same; the small units are placed differently
      (otp_ctrl in the big partition; CSRNG and EDN1 with OTBN; HMAC with KMAC). Its
      2-thread partition costs 625k TSC per cycle against cry3c's 507k (edge 400k vs
      339k), far more than otp_ctrl's 2.5% profile share predicts. The model scored the
      two equal (651k vs 646k).
    - *Model.* Busy per partition is the edge eval (main-clock work), plus one derived
      eval per cycle (derived-clock work plus a fixed cost), plus active-link evals,
      plus the falling edge. Wall time is the max of the runtime-thread loads and, for
      each derived eval, the slowest edge eval it actually waits for plus itself. A
      unit's derived-clock share is estimated from its clock ports (crude: OTBN's EDN/OTP
      clock port counts it as partly derived). It ranks cry3c ahead of cry4r, as
      measured. Still provisional: it is calibrated on one design.
    - *Session drift.* cry3c against Verilator 4T measured 1.05× in one quiet session
      and 1.00× in the next, each with tight spreads over 7 runs, so between sessions
      the ratio moves by ~4%. Parity holds; "5% faster" does not hold in every session.
    - *Where this leaves the approach.* The rules get the structure right from the design
      alone: which units must be together, which receivers to separate, the 2-thread
      big group, OTBN with the receivers. Placing the last few small units is within
      the model's error (the monolithic profile misweights some units by several times),
      and that placement was worth 9% here. So the pipeline is: rules → a shortlist of
      packings → build (15–40 min seeded) and profile the top few → refit per-unit
      costs from the measured partition costs (tools/costs.py `fb`, tools/costmodel.py
      `types`) → rerank. A model that ranks cold, without measurement, would need
      per-unit costs measured in context rather than taken from the monolithic profile.
    - *Profile-guided refit* (`autopart --refit SPEC:VT:LOG ...`, then `--fb`): per-unit
      cost factors and per-eval costs fitted by ridge regression to 7 measured splits.
      Busy-time error drops from 12.6% to 7.1%. Factors: lc_ctrl ×3.1, otp_ctrl ×1.9,
      keymgr ×1.9, KMAC ×1.3; PLIC ×0.4, xbar_main ×0.65, AES ×0.8. Even fitted on
      these same runs, it still ranks auto1 (684k) ahead of cry3c (692k), which measures
      9% faster. So per-unit weights are not what is missing; the model's account of how
      evals and waits combine is. With the corrected weights the rules are also unstable
      at the 52% cap: they turn pwrmgr, rstmgr and AST (a clock source) into
      receivers. Next: rank shortlists by replaying the eval graph from the gsplit
      analysis (phases and need sets are exact there, ~10 min per candidate seeded)
      instead of the unit-level approximation; and add an affinity rule for clock
      sources (AST, clkmgr) with their clock consumers.
  - *Follow-up: workloads, core budget, where the overhead goes* (2026-11-26, evening).
    - *Workloads* (`designs/ot/sw/wl/`, `tools/ot_workload.py`). The models read the ROM
      image at startup, so a workload switch rebuilds nothing.
      - `crypto`: AES, KMAC, HMAC, CSRNG and OTBN each iteration.
      - `periph`: a fast UART with RX, GPIO, and reads across the peripheral crossbar.
      - `cpu`: SRAM sorting only.
      - `idle`: WFI with timer wakeups.

      Two findings about the old benchmark. Its 100k cycles were mostly boot (the CPU starts at
      ~50k). And `base` is UART-bound: a line takes as long as an iteration. The AST RNG
      model is too slow to seed CSRNG/EDN from entropy within a benchmark (a 4-bit sample
      per ~120 TL clocks), so `crypto` instantiates them with flag0 while entropy_src
      runs in the background. All workloads are exact on cry3c and cry4r for 250k cycles.
    - *Results* (exclusive, 400k cycles, medians of 3, vs Verilator 4T): crypto 1.04×,
      cpu 1.04×, base 1.02×, periph 1.00× (cry4r 1.02×), idle **0.96×**. Steady state
      after boot gives the same ratios. Verilator 4T is the best Verilator configuration
      on every workload (1T 2.2–2.5k, 2T 3.3–3.9k, 4T 4.7–5.9k cycles/s). The ranking of
      splits does not change with the workload: cry3c leads auto1 and cry3 by 7–10% on
      all five. So the structural rules carry over between workloads. How close the best
      split gets to Verilator does not.
    - *Idle loses because of the per-eval fixed cost.* When the CPU sleeps, the rest
      partition shrinks by 21% (581k → 457k TSC per cycle), about as much as Verilator does.
      The crypto partitions barely shrink (514k → 492k, 442k → 407k), and p0 (OTBN with
      the receivers) becomes the bottleneck.
    - *Core budget* (cry3c built single-threaded for 1–3 cores, pinned with taskset):

      | cores | 1 | 2 | 3 | 4 |
      |---|---|---|---|---|
      | base: cry3c vs Verilator NT | 0.80 | 0.70 | 0.91 | 1.01 |
      | idle | 0.79 | 0.70 | 0.95 | 0.95 |

      From 1 to 3 cores the split speeds up 2.17× (72% parallel efficiency); Verilator
      speeds up 2.18× from 1 to 4. So the split wins on parallel efficiency and loses on
      a ~25% serial overhead. With 2 cores, 3 partitions don't balance.
      `HDLPDES_VTHREADS` is fixed at build time: running a binary with more threads than
      cores (Verilator's workers and our steppers both busy-wait) is 10–20× slower.
    - *Where the serial overhead goes* (1 core, base, TSC per cycle). Partitions: edge evals 1,243k,
      extra evals 251k, falling-edge evals 213k; 98% of the time is in evals. Monolithic
      1T: rising eval 1,295k, falling and input evals 82k. perf shows the whole
      overhead is Verilator's input-combinational region (`ico`): 23% of single-core
      time (p0 15%, p1 5%, p2 2.4%). In p0 it is 55% of the partition's time (~267k TSC
      per cycle), more than its sequential logic. Verilator 5.032 sets
      `__VicoFirstIteration` on every `eval()` and runs every ico function under that
      bit, so all logic fed by boundary inputs reruns on each of p0's 2.5 evals per cycle.
      Its data inputs change in only ~22% of those evals (channel change counts). The
      falling-edge skip from Rocket (below, 2026-11-22) does not apply on Earl Grey. It
      needs no latches, no derived clocks from other partitions and no negedge logic,
      and every Earl Grey partition holds clock-gate latches.
    - *Next: change-gated ico.* Post-process each partition's generated C++. Per ico
      function, extract the top-level inputs it reads and the variables it writes. Then
      run a function only if one of its inputs changed since the last eval, or an
      earlier function that ran wrote something it reads, or its own internal trigger
      fired. Logic that also depends on internal state already has copies in the
      act/nba regions, so skipping ico when its inputs are unchanged should be exact
      (to be confirmed by xcheck on all workloads and the regression list). Estimated
      gain: p0 drops from ~490k to ~300k TSC per cycle. That would remove idle's
      bottleneck and most of the 1-core overhead.
  - *Change-gated ico* (2026-11-27): `tools/icogate.py` (default on since 2026-11-27; `HDLPDES_ICOGATE=0` disables)
    It was opt-in until Rocket and the regression list passed with it (below).
    - Per-function gating fails: Verilator merges p0's ico into a few multi-megabyte
      functions, each of which reads all 101 inputs. The gating is per statement instead.
      Inputs are split by the size of their forward cone through the ico pass. 84 of
      p0's 101 inputs, including the clock (3 statements: the clock-gate latch and the
      gated-clock AND), together reach 3.3% of the code. 17 inputs (TL-UL buses,
      resets, a second clock) reach the rest. On an eval where none of the 17 changed,
      the first ico iteration runs only the slice for the small inputs.
    - First version not exact: base and crypto diverged at about 85k and 67k cycles.
      The slice missed variables written more than once per pass, such as an FSM
      `state_d = state_q;` default followed by a conditional update, or the `dst_ack_d`
      defaults of `prim_sync_reqack`. Only the update ran, so it started from the
      previous pass's final value. The slice is now a fixpoint: later writers of
      anything rewritten, and earlier writers of multiply-written values a slice
      statement reads, are added too (+20 statements in p0, +6 in p2).
    - Exact on all five workloads over 250k cycles. Exclusive lease, 400k cycles,
      median of 3; gated against ungated (same code, `ot_eg_cry3c_ng`) and Verilator 4T:

      | workload | gated vs ungated | ungated vs Verilator 4T | gated vs Verilator 4T |
      |---|---|---|---|
      | crypto | 1.011 | 1.017 | 1.028 |
      | periph | 1.019 | 0.987 | 1.006 |
      | cpu | 1.025 | 1.005 | 1.030 |
      | idle | 1.121 | 0.971 | **1.088** |
      | base | 1.026 | 0.995 | 1.021 |

    - TSC per cycle: p0 drops 494k → 333k (base) and 469k → 310k (idle), p1 drops
      440k → 378k, and p2 barely moves (633k → 610k). p2 (CPU, crossbar, rest) is now
      the bottleneck on every workload, with p0 at about half of it. *Next:* rebalance
      with the gated costs, moving work from p2 to p0. The cost model has to price an
      instance's ico logic by how often its big inputs change, not per eval.
    - Partition generation is not fully deterministic. Two builds from the same seed
      gave p2 netlists that differ in some output port widths. Both were exact. (Later:
      ports were numbered in the order of a Python set, which changes with the hash seed
      of each run. They are now sorted, 2026-12-22; not yet confirmed by building one
      spec twice.)
    - *Rebalanced with the gated costs:* `ot_eg_cry3e0` moves entropy_src and EDN0 from
      the rest partition to OTBN's, and `ot_eg_cry3e1` moves them to KMAC's. Both are
      exact on all five workloads for 150k cycles. Same session, 400k cycles, median of 3,
      against Verilator 4T:

      | workload | cry3c gated | cry3e0 | cry3e1 |
      |---|---|---|---|
      | crypto | 1.054× | **1.092×** | 1.032× |
      | periph | 1.045× | **1.066×** | 1.009× |
      | cpu | 1.051× | **1.099×** | 1.029× |
      | idle | 1.092× | **1.095×** | 0.952× |
      | base | 1.046× | **1.092×** | 1.029× |

      On base (TSC per cycle), moving the two units adds about 140k to p0 (326k → 466k)
      but takes only about 45k off p2 (542k → 496k). Moved away from the AST whose RNG it
      samples in the same step, entropy_src costs extra evals. p2 still sets the pace and
      p1 (~373k) has the slack. What is left in p2 (CPU, crossbars, peripherals on
      clocks derived in p2) is harder to cut.
    - *Regression list and Rocket with gating:* all exact at 1 and 4 threads (rocket_s4
      s4_008 30k cycles; mdsoc_4x2 hier with uneven clocks, metis, and lk link4; picorv32_mc4
      hier and metis; systolic16 band and metis). Every partition model was transformed.
      rocket_s4 s4_008 at 4 threads, exclusive, 7 reps: 129.3k cycles/s gated against
      122.4k ungated (+5.6%). That is 1.61× Verilator 4T (80.3k), against 1.52× ungated
      in the same session. Gating is now the default.
* **Phases 3 and 4 completed as far as one machine allows** (2026-11-26). Every item
  below is exact against monolithic Verilator; the regression list passes with each
  feature on.
  - *Optimistic execution* (phase 3; `HDLPDES_OPT=1` at generation and at run time,
    `HDLPDES_OPT_D` = window in half-cycles, `HDLPDES_OPT_MAXSTATE`).
    - *When it speculates.* A step blocked on an input channel speculates if the
      partition's model is single-threaded and its state is small. The channel must
      either rarely change, or be predictable. "Predictable" means a narrow channel
      whose last 16 messages have constant spacing, a constant horizon offset, and
      values repeating with a period of 1–6 messages (a divided clock).
    - *While speculating.* It saves a checkpoint (Verilator `rootp` memcpy plus the
      stepper's state, message history and output dedup buffers). It applies "no
      change" or the predicted messages and keeps going. It buffers its outputs and
      holds its input slots.
    - *Release is causal.* Every buffered output records how many speculative
      assumptions (channel, bound) had been made when it was produced. It is
      published as soon as those, and only those, are confirmed by actual messages
      (actual horizons, tracked apart from predicted ones). A first time-based release
      rule deadlocked with combinational and derived-clock phases between partitions.
      A partner partition waited for an output held back by an assumption it did not
      depend on.
    - *Mispredict.* A message that changes a value it assumed, or differs from a
      prediction, restores the checkpoint, re-reads the held slots and backs off on that
      channel. Outputs already published are suppressed on re-execution (identical,
      since the inputs were confirmed); their dedup state is still updated.
    - *Exactness.* Receivers never see a speculative value, so there are no
      anti-messages and no cascading rollback. That also makes it safe across
      processes, so "conservative between machines, optimistic within" needs nothing
      more.
    - *Results.* clksoc dom4 (divided clocks crossing partitions), 200k cycles: about
      490k speculations and 610k predicted messages; about 1–2% rolled back. Exclusive
      timing: 0.851 s with optimism vs 0.829 s without, so 2.6% slower. The
      partitions are rarely blocked, and checkpoints plus rollbacks cost more than the
      waiting they remove. mdsoc_4x2: neutral.
    - *Earl Grey cry3c* (exact for 150k cycles): the receivers' partition speculates on
      the io÷4 clock (predicted) and its rarely-changing inputs. That gives about 130k
      speculations and 175k predicted messages per 100k cycles, with ~90 rollbacks.
      Speculation window 4 half-cycles: 9% slower. When the confirming messages arrive,
      the partition is busy running ahead, so the outputs others wait for are released
      late. Window 2: 4% slower. Window 1 (now the default): neutral (20.3–20.7 s vs
      20.4–20.6 s). With need sets, cry3c is bound by its 2-thread rest partition's
      own busy time (~507k of a ~541k cycle), not by waiting, so there is no latency
      left for optimism to hide. Optimism needs lookahead-poor, wait-bound
      partitions, which none of the measured designs has after need sets.
    - *Generation condition*: single-threaded partitions; designs with negative-edge
      flops are allowed (the checkpoint covers all model state).
  - *Several processes over TCP* (phase 4; `HDLPDES_PROCS=a,b,...` maps partitions to
    processes, `HDLPDES_THREADS_PER_PROC`, `HDLPDES_TX_STATS=1`).
    - *How it works.* Each process builds and steps only its partitions. Every channel
      between processes is a TCP connection, set up on loopback before `fork()`; across
      machines only that setup needs a rendezvous. The producing partition's thread
      drains the ring after each step and sends frames. Each message carries its time,
      horizon and changed flag, plus the values only when they changed. A polling
      thread per process writes incoming messages into the local rings, so steppers are
      unchanged. Children's recorded outputs are merged by the parent.
    - *Exact:* mdsoc_4x2 split on its die links across 4 processes, pin-level and
      transaction-level; Earl Grey `cry3c` across 3 processes.
    - *Cost* (exclusive, loopback):

      | | threads | processes |
      |---|---|---|
      | mdsoc_4x2, 200k cycles | 0.29 s | 26–33 s |
      | Earl Grey cry3c, 30k cycles | 5.8 s | 20.9 s |

      Each link channel needs a message every link cycle (≈ 30 bytes; the 24-byte
      header dominates). Each wait between partitions within a cycle adds a network
      round trip. With one-cycle lookahead nothing amortizes that.
  - *Frames batched to the lookahead* (declared sender-side lookahead; spec
    `"lookahead"`, written by `tools/gen_mdsoc.py --lookahead`).
    - *Declaration.* For a unit output bit, it names the design outputs holding the
      bit's values 1 … L−1 clock cycles ahead. Here these are the TX link pipeline's
      stage registers (`d2d_tx.pipe_state`, exported by `d2d_channel_lk`).
    - *Resolution.* gsplit maps each declared bit to the sender partition's channel
      bits and exported state bits, following `$pos` copies (`_lookahead`). A channel
      qualifies when every bit is covered, it changes only at one clock's rising edges,
      and it sits at phase (0, 0).
    - *Publishing.* Once reset has settled, the sender publishes that channel's messages
      up to L−1 cycles early, each time once and in time order; on a full ring it
      publishes later. Receivers are unchanged: their horizon simply runs ahead, so a
      frame carries several cycles.
    - *Checking.* A wrong declaration would show as a mismatch against monolithic
      Verilator.
    - *Results.* Exact with 1 and 4 threads and over 4 TCP processes, for LAT 4 and
      LAT 16. The mdsoc link split over loopback TCP (4 processes, 200k cycles,
      exclusive, medians of 3):

      | link | wall | frames per process | vs threads |
      |---|---|---|---|
      | no lookahead | 34.5 s | ~330k | ~120× slower |
      | lookahead 4 | 12.2 s | ~100k | ~47× |
      | lookahead 16 | 4.1 s | ~27k | ~15× |

      Frames drop roughly in proportion to the lookahead, and the wall time follows.
    - *Unchanged messages run-length encoded.* A run of messages that change no value
      is one 8-byte word. The receiver regenerates their times and horizons, since a
      channel's consecutive messages fall on consecutive change times (`nxt`). The
      sender only run-encodes a message when that holds, and sends it explicitly
      otherwise. Exact on all three link variants and on Earl Grey over 3 processes.
      Same benchmark:

      | link | wall | bytes per process |
      |---|---|---|
      | no lookahead | 21.3 s (from 34.5) | 4.2 MB (from 12.3) |
      | lookahead 4 | 5.9 s (from 12.2) | 1.6 MB (from 10.4) |
      | lookahead 16 | 2.0 s (from 4.1) | 0.5 MB (from 9.9) |

      Together, lookahead and run-length encoding take the 4-process TCP run of the
      LAT-16 link from 34.5 s to 2.0 s (17×), 7.7× the in-process threads. Deriving
      the lookahead declaration automatically, by detecting pure register chains in
      front of boundary outputs, is the remaining step towards making this general.
  - *Transaction-level boundaries* (`tools/gen_mdsoc.py --txn`, `designs/rtl/d2d_txn.v`).
    The die-to-die link carries whole words through the same LAT pipeline. It keeps
    the serializer's busy/beat counter, so flow control and arrival cycle are
    unchanged. `mdsoc_4x2` and `mdsoc_4x2_txn` agree at every die port on all 20,000
    cycles. So "compared at the transaction level" is checked exactly here, which
    holds because the link latency is modelled cycle-true. Split on the link
    (`designs/specs/mdsoc_4x2_link4.json`), both are exact. The boundary is 33 bits
    changing once per word, instead of 10 bits changing every beat. On the wire the
    two are about equal (2.98 vs 3.07 MB per 50k cycles), because per-cycle headers
    dominate until lookahead batching exists.
  - *Topology-aware mapping* (`tools/procmap.py PROFILE --procs M`). From a profile, it
    chooses which partitions share a process. It keeps same-step channels inside a
    process (their receiver waits for a message of the same time step, so each crossing
    adds a round trip per cycle), minimizes header and value traffic, and balances busy
    time. On Earl Grey, every 2-process mapping of
    cry4r/bal4b crosses at least two combinational channels. (Later: with the values that
    cross predicted, x4ap runs at 29.6k cycles/s across an emulated 50 µs link, see
    *Optimism on gated splits*. Without prediction, machine boundaries belong at die or
    link interfaces, as the plan says.)
  - *Schedule replay* (phase 1; `tools/gsplit.py predict`, `replay_schedule`).
    - *What it does.* `_schedule` now builds each partition's phase list and per-phase
      wait sets, shared by the runtime generator, so the prediction replays the
      runtime's actual schedule. It covers edge evals, the phases with the channels
      they wait for, and falling-edge evals. Senders' falling-edge evals are not waited
      for, because rising-only channels' horizons cover them. Thread sharing follows
      `p % R`. The structure is saved to `schedule.json`, so costs can be changed
      without the ~10-min analysis.
    - *Status.* Structure exact, costs not. It predicts cry3c at 760k and cry4r at
      760k TSC per cycle against ~541k and ~619k measured. The rest partition comes
      out at 680k busy against 507k measured: the per-unit derived-clock share (from
      clock ports) and the per-eval costs are the weak inputs. The phase-4 open items
      above, and this calibration, are where the work continues.
  - *Not feasible here:* phase 0's CVA6/OpenPiton and the 16–64-core machine or second
    machine; phase 5 (an upstream Verilator mode) is gated on these phases showing a
    general win, which so far holds on Earl Grey (1.00–1.05×), Rocket (1.57×) and the
    synthetic multi-die/multi-clock designs. (Against Verilator 5.032. Current versions
    are faster, see *Re-baselined against current Verilator*.)
  - *Clock-source rule* (`autopart --rules`): `cdcmap` lists units whose outputs drive
    other units' clock ports (on Earl Grey: clkmgr, pinmux for the JTAG clock, the AON
    divider; AST's clock models are bypassed in this benchmark configuration). They
    are never made receivers.

* **Change-gated functions** (2026-12-17): `tools/nbagate.py`, opt-in (`HDLPDES_NBAGATE`).
  - *Why.* With the ico region gated, Earl Grey's partitions spend their time in
    Verilator's act and nba logic functions, which run whenever their trigger fires. About
    0.2% of the state words change per cycle, so most runs rewrite the values already
    there. A prototype (`build/experiments/activity-2026-12-17`, not tracked) that skipped
    such runs reached 1.8–1.9× Verilator 4T on three threads.
  - *How it works.* It is a post-pass over each partition's generated C++, after icogate:
    - *Analysis.* For each logic function, a statement-level pass finds the root members
      it reads before writing them (upward-exposed reads) and the ones it writes.
      Verilator's helper macros are classified from `verilated_funcs.h`: which arguments
      they write, and which write their output whole. A function that calls anything else
      (system tasks, DPI, time) runs whenever triggered. So does one that reads a member
      written by code that is not gated.
    - *Run.* A dirty function whose trigger fired goes through `ng_run`. It saves the
      members the function writes, calls it, compares, and marks two sets dirty: the
      readers of every changed word (through a word → readers table) and the other writers
      of every changed block. Input ports are compared with a copy taken at the previous
      eval. Memories over 2 KB are not compared; their write statements set a flag.
    - *Layout.* Tracked members move, within the root class, into groups that share a set
      of writing functions, input ports first. A function's outputs are then a few runs
      of 32-byte blocks. `static_assert`s check the modelled offsets.
    - *Schedule.* The act and nba regions are scanned through a dirty bitmap in
      Verilator's call order, each call site with its guard (trigger words and masks). A
      function called from several regions has one bit per call site. Act triggers are
      evaluated per group of statements that share previous-value variables or
      temporaries, and only for groups whose watched members changed; a skipped group's
      triggers are false. Groups that watch input ports run on every eval, because the
      runtime updates clock previous values directly when it skips a falling-edge eval.
    - *Integration.* All gate state is in the root object, so it is carried by a
      checkpoint (a root `memcpy`) and kept separately by partitions that share a class.
      Both evaluation paths are compiled, and `__VgOn` picks one per instance at run time
      (`HDLPDES_NBAGATE=1`, a per-partition list, or `auto`). `gsplit.py profile` with
      the flag profiles both and saves the cheaper choice per partition. A gated build
      has its own directory (`_gated`), seeded with the ungated build's expansion rounds.
      Multithreaded partition models are not gated.
  - *Exactness.* Everything matched monolithic Verilator cycle by cycle:
    - the regression list gated (`tools/test.py --split --gated`, 14 configurations,
      plus the rest of the sweep), and ungated after the change;
    - the checkpoint test (`HDLPDES_CKPT_TEST=5`) and optimistic execution
      (`HDLPDES_OPT=1`, with real rollbacks, e.g. 52 on one clksoc partition) on gated
      clksoc, mdsoc_4x2 and mdsoc_4u builds, with 1 and 4 threads;
    - Earl Grey cry3e0, gated, on all five workloads over 150k cycles with 3 threads, and
      on `base` with 1 thread; with `auto`, on all five over 1M cycles (2026-12-18);
    - Rocket `s4_008`, gated, over 30k cycles with 1 and 4 threads.
  - *Per-partition profile* (TSC per cycle over 20k cycles, gated vs ungated):
    - Earl Grey on `base`, 3 threads: p0 50k vs 413k, p1 187k vs 352k, p2 116k vs 592k.
      All three gated. Runs per cycle are 16, 17 and 50; 34%, 35% and 63% of them
      changed nothing. p1 (AES, KMAC, CSRNG, EDN1, keymgr) is now the bottleneck at 53%
      of eval time.
    - Rocket, clksoc and mdsoc_4x2: every partition is cheaper ungated, so the profile
      leaves them ungated. They run 2–5 coarse functions per cycle, most of which change
      something, so there is little to skip. The bookkeeping costs about 0.4–0.7k TSC per
      run on clksoc and mdsoc, whose largest function saves about 1 KB per run. On Rocket,
      where the largest saves are 1.9–9.9 KB, it costs 0.6–2.8k.
  - *Results.* Exclusive lease, 150k cycles, median of 3, against Verilator 4T in the same
    session. The gated split is cry3e0 with three single-threaded partitions on 3 runtime
    threads (`HDLPDES_NBAGATE=auto`, i.e. 1,1,1); the 1-core column is one run.

    | workload | Verilator 4T | cry3e0 (1 + 1 + 2 threads) | gated, 3 threads | gated, 1 core |
    |---|---|---|---|---|
    | crypto | 31.2 s | 1.07× | **1.91×** | 1.27× |
    | periph | 29.6 s | 1.09× | **2.10×** | 1.54× |
    | cpu | 31.1 s | 1.12× | **2.02×** | 1.54× |
    | idle | 26.4 s | 1.11× | **3.87×** | 2.38× |
    | base | 31.0 s | 1.11× | **2.02×** | 1.52× |

    - That is 1.8–3.5× over the ungated split. Against Verilator 4T in its own session,
      it is 5–17% better than the prototype's gated split, which reached 1.86×, 1.81×,
      1.82× and 3.30× on cpu, crypto, base and idle. The layout by writer set saves and
      compares less per run.
    - Most of the gain is the gating, which also works on one core. Three threads add
      1.3–1.6× over one.
    - Rocket (same session, 150k cycles): `auto` (all ungated) runs in 1.03 s, the same
      as the ungated split. Gating every partition takes 1.62 s on 4 threads and 6.14 s
      against 4.57 s on 1 core.
    - One Verilator run on cpu took 40.1 s against 30.8 and 31.1 s for the others; the
      median is unaffected.
  - *Re-measured past boot* (2026-12-18). The 150k-cycle runs were about one third boot. The
    CPU starts at ~50k cycles, and the earlier Earl Grey benchmarks used 400k cycles for that
    reason. Each configuration now ran for 150k and 1M cycles, 3 reps with rotating order,
    in one exclusive lease per workload (all "quiet"). The steady state is cycles 150k–1M:
    850k / (median t(1M) − median t(150k)). The UART timeline puts every workload in its main
    loop by then: `crypto` setup done at 54k, `periph` lines every 9k from 56k, `idle`
    wakeups every 40k from 90k, `base` and `cpu` iterations of 59k and 74k cycles.

    | workload | Verilator 4T, steady | ungated split | gated 3T, first 150k | **gated 3T, steady** | gated 1 core, steady |
    |---|---|---|---|---|---|
    | crypto | 4,571/s | 1.08× | 1.99× | **1.86×** | 1.24× |
    | periph | 4,978/s | 1.08× | 2.15× | **2.02×** | 1.59× |
    | cpu | 4,612/s | 1.11× | 2.04× | **1.92×** | 1.58× |
    | idle | 5,907/s | 1.10× | 3.89× | **6.41×** | 3.81× |
    | base | 4,783/s | 1.09× | 2.04× | **1.96×** | 1.58× |

    - Boot flatters gating by 4–7% on the active workloads. Verilator's rate barely changes
      after boot (4.78k → 4.61k on cpu), while the gated split's drops more (9.75k → 8.88k).
      On `idle` it is the other way: after boot the CPU sleeps most of the time, so gating
      gains more (3.89× → 6.41×).
    - Gated function runs per cycle on `base` (first 150k → steady): p0 12.7 → 13.9,
      p1 7.4 → 4.0, p2 119 → 126; the share that changed nothing stays at 32–36%, 39–40%
      and 49–50%. The activity profile after boot is close to that of boot, slightly busier.
    - Spreads were 0.2–2.9% over the 1M-cycle runs. One Verilator 4T run of the first 150k
      cycles on crypto took 72.5 s against 31.4–31.5 s; the medians are unaffected.
    - Still against Debian's Verilator 5.032 for both the baseline and the partitions.
      Upstream has since added change-gated ico (5.050), cheaper evals without waking
      workers (5.054) and instance grouping (`threads_group`, 5.055-devel), so the
      monolithic baseline should be re-measured on a current Verilator.
  - *Re-baselined against current Verilator* (2026-12-18/19). Verilator 5.054 and master
    (3dd6e3d, 5.055-devel) built from source match 5.032 cycle for cycle on Earl Grey and
    Rocket, and run them 2–3.6× faster. Master's generated Earl Grey code is about half the
    size (1.02M lines against 2.33M; no act-region logic, 706 nba_comb functions against
    3,712). Best Verilator on Earl Grey: master 4T with `threads_group` on the large IP blocks
    (16.4–17.5k cycles/s steady; 1T 6.0k; 4T 15.4k; PGO 16.6k; cry3e0-like worker pinning
    13.3k). On Rocket: master 4T with `threads_group` on `RocketTile`, 169.1k. Every SoC win
    above was against 5.032 and was gone: cry3e0 gated 0.50–0.59× (idle 2.19×), Rocket 0.85×.
  - *Partitions compiled with current Verilator* (2026-12-19). `HDLPDES_VERILATOR` picks the
    verilator; builds get a `_v<version>` directory. Two runtime fixes for 5.050+ code:
    falling-edge skips must update every previous-value variable of a clock (one per region)
    and tolerate those of non-clock input ports (ico change detection keeps one per port;
    without this the Rocket split ran every fall: 452M TSC per 200k cycles on p0). icogate is
    off on 5.050+ (built in). nbagate has a second code shape: ports flattened out of
    `__VprimaryPorts`, the gate entered from `eval_sample` and `eval_body__{ico,act,nba}`,
    guards on trigger arrays, act triggers ungated, `-fno-inline-cfuncs` (costs the ungated
    path about 5% on Rocket).
    - *Rocket* (steady 300k–1.5M): split compiled with master 137.5k, with 5.032 142.8k,
      Verilator master + group 169.1k (0.81–0.84×). Four tiles and the L2 (about 1.85G TSC
      per 200k cycles each with master) on four partitions: one holds two. Gated it is 1.6×
      slower (1–9% of function runs change nothing).
    - *Earl Grey, cry3e0 with master* (base, 150k–400k): ungated 1 + 1 + 2 threads 0.93×,
      gated 0.80×, gated build with the gate off 0.68×. Gated, p0/p1 cost 12k/17k TSC per
      cycle (131k/115k ungated) and idle half the time; p2 (CPU, crossbars, peripherals,
      memories, clock managers) costs 204k gated, 185k ungated on 2 threads.
    - *Rebalanced for gating:* `cry3m` moves flash control and the I/O peripherals (pinmux,
      GPIO, I2C ×3, UART ×4, SPI host ×2, SPI device, USB, pattgen, PWM, ADC, sysrst) to the
      crypto partitions: 1.21× on base. `cry3n` also moves the PLIC, debug module, aon timer,
      sensor control and retention SRAM: per cycle p0 14k, p1 50k, p2 121k (ungated 166k,
      196k, 115k). Exact over 1M cycles on all five workloads.
    - *Full benchmark* (150k and 1M cycles, 3 reps, one exclusive lease per workload, quiet,
      spreads 0.3–3.9%), steady state against master 4T + groups:

      | workload | best Verilator | 5.054 4T | ungated cry3e0 (master) | **gated cry3n (master)** |
      |---|---|---|---|---|
      | crypto | 16,622/s | 0.78× | 0.98× | **1.32×** |
      | periph | 16,423/s | 0.79× | 0.97× | **1.36×** |
      | cpu | 16,618/s | 0.78× | 0.97× | **1.34×** |
      | idle | 17,519/s | 0.76× | 1.09× | **5.54×** |
      | base | 16,575/s | 0.78× | 0.96× | **1.32×** |

      On one core, gated cry3n runs base at 12.7k, 2.11× master 1T (6.0k).
    - *CPU partition ungated* (`HDLPDES_NBAGATE=1,1,0`; second session, all quiet, exact over
      1M cycles on all five): crypto 1.51×, periph 1.38×, cpu 1.52×, base 1.42×, idle 2.21×,
      against 1.31–1.34× and 5.56× all gated in the same session. Gating p2 pays only when
      the CPU sleeps.
    - *Synthetic designs:* master is slower than 5.032 on clksoc_c8 and mdsoc_4x2 (both
      picorv32-based; 1T 71k vs 90k, 171k vs 214k) and 2.8× faster on systolic16. Best split
      against best Verilator of either version: clksoc_c8 1.79×, mdsoc_4x2 4.47×, systolic16
      1.29× (best splits compiled with 5.032 in all three).
  - *Per-bit dependencies and the CPU / bus cut* (2026-12-21). `_edges` let every output bit of a
    word-wide cell depend on every input bit, and every asynchronous memory read port on every
    address. On Earl Grey that made 506M dependencies out of 15.9M and tied signals that only share
    a bus into loops, so every cut between the CPU and the crossbar looked impossible. `_bitkids`
    now follows single bits through bitwise logic, adders (carries only go up), muxes and latches.
    The result is always a subset of the old one (checked net by net), and it leaves every other
    split in the regression list unchanged.
    - `x4cp` = cry3n with the main Ibex core alone in p3 and its lockstep shadow in p0:
      2.40× / 2.69× / 1.89× / 2.37× / 5.25× best Verilator on base / cpu / crypto / periph / idle
      (cycles 150k–400k, 3 runs, `HDLPDES_NBAGATE=1,1,0,0`, `1` on idle). Exact over 400k cycles
      on all five.
    - A split built from the coarse trace by a script that skipped the loop check lost one
      dependency and diverged only at cycle 53,595. `Split.build()` now refuses a split with a
      loop, and splits are checked over at least 400k cycles.
  - *Optimism on gated splits* (2026-12-21, prototype in `build/experiments/`, not in the tool).
    Time Warp over the same partitions, with checkpoints of the changed blocks only and values
    predicted from their history.
    - On one machine it loses: on x4cp the conservative runtime is 10–39% faster on every
      workload. Waiting inside a cycle is too short to win back the cost of checkpoints.
    - Between machines it wins, if only the messages that cross the link are predicted. On two
      emulated machines (x4ap, `base`) conservative / hybrid run at 13.7k / 30.6k cycles/s with no
      added delay, 4.8k / 29.6k at 50 µs and 0.3k / 25.5k at 1 ms. Putting the CPU and the bus on
      different machines costs the hybrid 29–44%.
    - So the synchronization to use is conservative between cores and optimistic on the link. This
      has run only on an emulated link, never on two computers.
    - *What that is worth* (2026-12-22, [OPTIMISM.md](OPTIMISM.md)): the alternative to prediction is
      waiting over the same link, or leaving the second machine off. Against the better of the two,
      prediction reaches up to 1.5× if one machine needs 1 to 10 link delays per simulated cycle, and
      0.9–1.3× above 30. For designs larger than Earl Grey, a link with 6 µs one way (a lean driver
      on gigabit cards) brings as much as prediction over TCP or more, so the link comes first.
    - *Many machines* (2026-12-25, same document; a model fed with the traffic between the cores of
      OpenPiton 2×2): to be twice as fast as waiting, a guess may be wrong in about 7% of the cycles
      per link. When code misses its caches, a link between two cores is at 14–24%, and with 32 cores
      per server something unexpected arrives in most cycles. So prediction needs rollback that stays
      with the core that a wrong guess reaches: then 1.2–1.4× on 16 servers and 1.3–2.0× on 64,
      otherwise nothing.
    - *Large partitions* (2026-12-26, same document; costs measured on models of up to 5.9 GB, then
      scaled): saving the state that a cycle changes takes 1–6% of the cycle, undoing it 0.4–4%. A
      server that works through 64 GB per cycle needs about 0.1 s for it, and the link adds 0.07–0.2
      ms. So saving alone costs more than waiting. From about 1 ms of work (0.6 GB) per server and
      cycle on, prediction is 0.95–1.07× as fast as waiting.
  - *Automatic partitioning* (2026-12-21 to 2027-01-01, `tools/autosplit.py`,
    [PARTITIONING.md](PARTITIONING.md)). The tool needs a design, a workload and a number of cores. It cuts
    the design into about 100 units, runs them once with a partition each, and records what every unit
    evaluates and sends. It then searches assignments of units to partitions by replaying the runtime on that
    record. The best candidates are built, compared with Verilator and timed, and their times correct the
    costs for the next search.
    - The same options for every design give 1.5 to 12.8 times the speed of the best Verilator on fifteen
      designs, 2.7 times in the geometric mean. Where there is a hand-made split, the automatic one runs 0.97
      to 1.85 times as fast (Earl Grey by the mean of its programs).
    - Designs that no option was chosen for: the XuanTie C910 (3.21×), the C906 (3.13×), OpenPiton (1.93×),
      VeeR EH1 (1.51×) and the Vortex GPU (2.21×), and, tried only after the tools were finished, the XuanTie
      E906 (1.53×) and BlackParrot (6.71×).
    - Most of the speed came from what the traces showed about the generated code: functions cut by activity
      (`tools/regroup.py`), a gate that decides per function at run time, evals that run only what the
      neighbours wait for, and boundary ports with only the bits that somebody reads (`tools/cut.py`).
    - A search tries splits that nobody would make by hand. That showed several ways to get wrong results,
      each now with a small design in the regression. None had touched a published number.
    - The test bench of the baseline evaluated monolithic Verilator four times per cycle, where one or two
      evaluations are enough. That makes Verilator 1% faster on Earl Grey, 3% on Rocket with four cores and 2%
      to 25% on small designs. Older results are as much too favourable to the splits.
  - *Next.*
    - Designs too large for a flat analysis, such as dies with tens of GB of state: cut them level by level,
      with equal blocks traced and compiled once ([PARTITIONING.md](PARTITIONING.md#what-could-come-next)).
    - Why master's clksoc_c8 and mdsoc_4x2 models are slower than 5.032's.
    - Optimistic run-ahead: tried on 2026-12-21 and slower on one machine (previous
      entry). The model had promised 1.8–2.1× over one gated partition for optimistic
      execution (at 1–3 µs per rollback) against 1.6–1.7× for conservative.
    - The same rewrite applies to monolithic Verilator: the prototype's gated monolith
      on one core ran about as fast as the gated split on one core. That is a candidate
      for upstream (phase 5).

## Review of 2026-12-22

A review by reading: all of `src/` and `tools/`, the documents, and the published work
([RELATED_WORK.md](RELATED_WORK.md)). Nothing was built or simulated, so the fixes below are checked only on
existing files and hand-made inputs. No published result was found to be wrong, but the 1.29× on systolic16
is uncertain, because the test bench of the baseline does work that the split avoids (*Measurement*, first
point).

### Fixed

- `gsplit.py` numbered the boundary ports in an order that changed with the hash seed of each run. It is
  now fixed. Splits with a cached `rounds.json` keep their numbering.
- `procmap.py` kept channels with a combinational phase inside one process. What costs a round trip per
  cycle is a *same-step* channel, one whose receiver waits for it in the time step it is sent in. That
  includes level-0 values that feed a combinational path, a divided clock or a gated clock. `gsplit.py
  profile` now marks these channels and `procmap.py` keeps them inside.
- Checks and patches that could silently do nothing: `xcheck_rtl.py` reported MATCH for empty dumps and for
  dumps of different length. `activity.py` now stops if its patch of the test bench does not apply.
  `partan.py` read registers on clocks that are not inputs as combinational logic and now refuses them.
- `split_run.py` compiled its partitions with the Verilator on the path, while its baseline followed
  `HDLPDES_VERILATOR`.
- `gsplit.py bench --no-mono` printed a speedup over Verilator that compared the split with itself.
- `search.py` looped without work until its time budget ended once every neighbour had been tried. It now
  stops.

Fixed since, with the automatic partitioner:

- The test bench of the monolithic baseline called `eval()` four times per cycle. It now makes one call per
  clock edge, and a second one at a falling edge only if something in the model could sample in between.
- `gsplit.py xcheck --state` (`tools/statecheck.py`) compares registers and memories bit by bit, with every
  split.
- `costs.py` and `activity.py` use the Verilator that `HDLPDES_VERILATOR` names, as the partitions do.
- The regression ran with the changes of this review, with both Verilators. Two builds of one spec with
  different values of `PYTHONHASHSEED` give identical partitions.

### Open findings

*Runtime* (`gsplit.py`). No design measured so far is known to trigger any of these.

- TCP receive thread (`_dist_main`): one thread per process serves all connections and spins while a ring is
  full. If the partition behind that ring waits for a message from another connection, both wait for ever.
  It takes a sender that gets more than 1,024 messages ahead, so a partition graph without feedback. Fix:
  skip a full ring and serve the other connections.
- Optimistic mode (`release`): publishing spins on a full ring. If the same thread steps the consumer, the
  ring never empties.
- Checkpoints copy the root object only. Verilator keeps the state of modules that it does not inline in
  objects of their own. None of the 504 partition models built so far has one, but nothing checks for it.
- The stepper advances one time unit at a time. That is fine for clock ratios, but virtual time in
  picoseconds (phase 3) would crawl. It needs a jump to the next event.
- The build key of a partition contains a hash of `nbagate.py` but only the word "icogate". After an edit of
  `icogate.py`, delete the `obj_*` directories (Verilator before 5.050 only).

*Measurement.*

- `procmap.py --alpha` defaults to 1 TSC cycle per byte. Gigabit Ethernet takes 8 ns per byte, about 25.

*Interpreted kernels* (`src/`).

- A register clocked by another register samples its data from before the time step. In Verilog and Verilator
  it sees the new value. `yosys2wnet.py` now warns. No netlist in the suite has such a register.
- Division by zero gives all ones, and the remainder gives the dividend. Verilator gives 0 for both.
- Every LP holds the state of all nets, and `buildFanout` is quadratic in the number of a cell's inputs. Both
  are fine at today's sizes.

*Small things.* `gen_ot.py` skips an entry of `PATCHES` that no longer matches its source (entries of
`CONFIG` do stop it). `designs/third_party/rocket/fetch.sh` fetches only `small_4_1` by default, while
`rocket_s8` needs `small_8_1`. `gsplit.py predict`, `autopart.py`, `activity.py` and `test.py` expect to be
started from the top of the repository. `costdata.py` assumes a TSC of 3.1 GHz.

### Experiments

The first three, short runs to finish this review, are done (*Fixed since*). Then, by expected value:

4. **The missing baselines.** One Rocket configuration and one test driver without DPI calls through
   Verilator, GSIM, RepCut, P²SIM and this project. GSIM, RepCut and P²SIM read FIRRTL, so the design has to
   be generated as FIRRTL and lowered to Verilog with CIRCT's `firtool` for the other two. P²SIM's paper puts
   all three ahead of Verilator on Rocket. The hand-made split of this project was behind it (0.84×). The
   automatic ones are ahead of it (1.78× with four cores, 1.47× with eight).
5. **The gate and the runtime apart.** Measured for every design in one session: Verilator, one gated
   partition on one core, and the split on four ([PARTITIONING.md](PARTITIONING.md)). Open: the ungated split
   in the same session.
6. **Two real computers.** On the emulated link the hybrid lost only 3% between no added delay and 50 µs, so
   it can start on plain TCP. First measure the one-way latency of TCP and of software RoCE between the two
   machines, because the conservative runtime does depend on it. `_dist_main` needs a rendezvous (it opens
   its sockets before `fork()`), and the prediction has to move from the prototype into the tool. Use a
   design with more parallel work than one machine can take. Earl Grey may not be one: moving more cores to
   it means cutting the bus or the CPU partition further.
7. **Wait time per channel** in `gsplit.py profile`: who waited for whom, and for how long, as SplitSim
   reports it. Today the profile has only the idle time of each partition. This would show which cut to fix.
8. **Compilers and counters.** clang and compiler PGO for both sides, and `perf` counters for the front end,
   the L1 instruction cache and the last-level cache. The literature calls Verilator's models front-end
   bound, and both cutting and gating relieve the front end.
9. **Throughput.** Measured on five designs: four copies of one gated partition, one per core, against the
   split ([PARTITIONING.md](PARTITIONING.md#one-long-run-or-many-short-ones)). Open: a machine where more
   cores share a cache.
10. **Lookahead found by the tool.** A chain of registers next to a cut, without logic in between, gives
    lookahead that a spec has to declare today. Lotus's compiler finds and creates such pipelines itself.
11. **An inexact mode, marked as such.** FireAxe adds one cycle of latency at latency-insensitive interfaces
    and about doubles its speed for 0.2–6.6% error in cycle counts. AXI, TileLink and credit-based links
    would allow it here.
12. **A machine with more cores and larger caches.** Every result so far comes from four cores and 6 MiB of
    L3.

## Phases

**0. Benchmarks and hardware (prerequisite).** Large designs, including ones with
multiple clock domains and well-defined inter-die or inter-cluster interfaces:
OpenTitan Earl Grey (several clock domains), multi-core Rocket / OpenPiton
configurations, CVA6, and a synthetic two-die SoC with a die-to-die link. A 16–64-core
machine, and later two machines on a LAN.
*Status:* done for Earl Grey, Rocket (4 and 8 tiles), the multi-die SoCs (pin-level
and transaction-level links), clksoc, OpenPiton with four CVA6 cores, BlackParrot with four
tiles, XuanTie C906, C910 and E906, VeeR EH1 and the Vortex GPU. Not done: the larger machine or
LAN (only a 4-core machine is available).

**1. Partition analysis without a simulator.** Yosys word-level graph with hierarchy
and clock domains preserved, annotated with cut type, profiled activity and estimated
compiled cost. A cost model predicts time per cycle for a candidate partition (max
over partitions of compute + communication + lookahead penalty). Compare
design-based, hypergraph, replication, loop-latency-aware and hierarchical
partitioners on the model; validate the model against measurements later. This is
fast to iterate and is where partitioning research happens.
*Status:* done, in these tools:
- `partan`: hierarchy, clock-domain, METIS, activity-weighted partitioners, loop latency;
- `costs` / `costmodel`: cost providers and fitted models;
- `ipart`: instance-level partitioning;
- `cdcmap`: same-step samplers;
- `activity`: port activity from one monolithic run;
- `autopart`: rules, model, search and per-unit refit;
- `gsplit predict`: replay of the runtime's own schedule;
- `autosplit`: replaces all of these for new designs. Its replay takes the costs from a run
  in which every unit is a partition.

Before anything is measured, its splits take typically 15% more or less time than it expects, after the first
round 9%. So it can rank candidates within about 10% only with one round of measurements. It also takes the
place of a loop-latency-aware refinement: a loop through several partitions costs in the replay what it costs
in the runtime. Open: declared lookahead in the replay, and a comparison of its delays between machines with
real ones.

**2. Split and compile.** Yosys `submod` (or hierarchy-based extraction) to emit one
Verilog module per partition with boundary ports; verilate each. The oracle carries
over: outputs compared cycle by cycle against monolithic Verilator and the
interpreted kernels.
*Status:* done (`tools/gsplit.py`: any partition, units compiled from source, exact
against monolithic Verilator on the whole regression list and all fifteen designs).
`tools/cut.py` now cuts the flat netlist, in place of `submod`.

**3. Single-machine runtime.** LP = compiled partition; virtual time per clock domain
in picoseconds; messages = changed boundary ports. Conservative first (a RepCut-like
baseline), then optimistic with periodic checkpoints and coast-forward, lazy
cancellation and absorption. Compare with Verilator 1 thread and N threads.
*Status:* done.
- *Conservative:* phases, need sets, loopbacks. Against the best Verilator of any
  version, the automatic splits: Earl Grey 6.08–9.02× on active workloads and 12.82× on
  `idle`, Rocket 1.78× (four cores) and 1.47× (eight), the synthetic designs 1.82–5.09×.
  The hand-made ones, with the gate as it was on 2026-12-21: Earl Grey 1.89–2.69× and
  5.25× (x4cp), but 0.96–0.98× and 1.09× without gating (cry3e0), Rocket 0.84×, the
  synthetic designs 1.29–4.47×.
- *Optimistic* (`HDLPDES_OPT`): checkpoints, rollback and re-execution,
  value prediction for periodic channels, causal release. It is exact. It is a net
  gain only on wait-bound partitions, which none of the measured designs has once
  need sets are in place. A second prototype on gated splits also loses on one machine
  (Progress, *Optimism on gated splits*).
- *Change-gated functions* (`HDLPDES_NBAGATE`, 2026-12-17) cut Earl Grey's partition
  costs by 1.9–8× and bring most of the gain there: gated cry3n on one core was already
  2.11× Verilator on one thread. With functions cut by activity (`tools/regroup.py`), one
  gated partition on one core is 6.8–9.1× Verilator on one thread, and 38.5× on `idle`.

**4. Distributed.** TCP or MPI transport, frames batched to the lookahead and
compressed, transaction-level boundaries, topology-aware mapping. Synchronization:
conservative between cores, and optimistic on links whose delay the lookahead does not
cover (the first plan had it the other way round).
*Status:* done on one machine.
- *Done:* TCP transport across processes (`HDLPDES_PROCS`; loopback, exact on mdsoc and
  Earl Grey), changed-only encoding, transaction-level die links (cycle-identical to
  pin level), topology-aware mapping (`procmap`).
- *Frames batched to the lookahead:* declared sender-side lookahead (link pipeline
  stages) publishes messages up to L−1 cycles early. Over TCP, frames per process drop
  12× and wall time 8.4× with L = 16.
- *Compression:* runs of unchanged messages are one word (12–20× fewer bytes).
- *Open:* deriving lookahead declarations automatically from pure register chains;
  prediction on the link in the tool itself (today a prototype in `build/experiments/`);
  a real second machine.

**5. Inside Verilator.** Only if phases 3–4 show a win: an alternative multithreading
mode emitting partitioned models plus this runtime, aimed at upstream.
*Status:* not started. It would need a Verilator fork and upstream review, which is
outside what can be done here. The win it is gated on exists on all fifteen
designs. Most of it on Earl Grey is change-gated evaluation (`tools/nbagate.py` and
`tools/regroup.py`, post-passes today). That also applies to monolithic models and needs
no partitions, so it is the first thing to offer upstream.
