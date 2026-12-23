# Design: optimistic parallel HDL simulation (gate level and RTL)

This document explains how hdlpdes maps Parallel Discrete Event Simulation (PDES)
concepts onto HDL simulation, and why each mechanism is built the way it is. The
kernel follows the Time Warp tradition of the WARPED / WARPED2 kernels from Philip
Wilsey's group at the University of Cincinnati: logical processes, optimistic
execution with rollback, cancellation strategies, GVT, fossil collection, and
bounded optimism.

It covers the interpreted kernels in `src/`. The compiled, partitioned simulator that
the current results come from (`tools/gsplit.py`: Verilator models under a conservative
runtime) is described in the [README](../README.md#how-it-works) and, with its history,
in the [ROADMAP](ROADMAP.md#progress).

## 1. Pipeline

```
RTL (Verilog) ──yosys (tools/synth.sh)──► gate-level JSON ──tools/yosys2net.py──┐
ISCAS .bench ────────────────────────────tools/bench2net.py─────────────────────┼─► .net
                                                                                 │
          ┌──────────────────────────────────────────────────────────────────────┘
          ▼
   hdlpdes: load → delay model → partition (gates → LPs) → kernel (seq | tw) → stats JSON
                                                                    │
                          tools/bench.py (sweeps) ──► tools/report.py (HTML report)
```

Yosys flattens the design and maps it to a small, fixed cell library: BUF, NOT,
AND, NAND, OR, NOR, XOR, XNOR, ANDNOT, ORNOT, MUX, plus a positive- or
negative-edge D flip-flop. Resets and enables are lowered into logic
(`async2sync`, `dfflegalize`), so the simulator needs only plain flops. The
netlist format is documented in [NETLIST_FORMAT.md](NETLIST_FORMAT.md).

## 2. Simulation semantics (shared by every kernel)

* **Values.** Three-valued logic (0/1/X). Nets start at 0 by default, or at X with
  `--xinit`.
* **Delays.** Each gate has an integer transport delay from a delay model:
  `unit` (all 1), `typed` (NOT 1, NAND/NOR/AND/OR 2, XOR/MUX 3, +1 for wide
  gates, flop clock-to-Q 2), or `random` (1–4). Time is an integer.
* **Timestep semantics.** All events at time *t* are applied first (phase 1).
  Then every gate triggered by a changed net is evaluated against the post-update
  values (phase 2). A gate whose new output differs from its *projected* output
  schedules an event at *t + delay*. The result is deterministic: it does not
  depend on the order events are processed within a timestep.
* **Flops** are triggered only by their clock. On a rising (or falling) edge they
  sample D's value from *before* this timestep, so a D change at the same instant
  cannot race with the edge. For a flop clocked by another flop (a divider) this differs
  from Verilog, where the divided clock and data launched by the same edge both change
  before the second flop samples, so that it sees the new data. No netlist in the suite
  has such a flop, and `tools/yosys2wnet.py` warns about them.
* **Stimulus** is a pure function of (seed, input bit index, phase): bit *i* in
  cycle *c* is bit *i mod 64* of `mix64(seed·K ⊕ (i/64)<<32 ⊕ c)`, so gate-level and
  word-level netlists of the same design (and the Verilator and Icarus testbenches)
  see identical values. The clock has half period *H* (default: critical path + 2).
  Data inputs take new pseudo-random values at each falling edge, and reset is
  asserted for the first 4 cycles.
  Because stimulus is a pure function, **every LP computes primary inputs
  locally**, so clock and reset fan-out never costs a message.

### Correctness oracle

Every gate-output transition `(time, net, value)` is hashed, and the hashes are
summed into a 64-bit **commit signature**. The sum is order-independent, so the
sequential kernel and any partitioned, optimistic, rolled-back execution must
produce the identical signature and transition count. Time Warp contributes a
transition only when it is *committed* (fossil-collected below GVT). Rolled-back
work therefore never reaches the signature, and a missing or duplicated
transition changes it.

The sequential kernel is in turn checked against Icarus Verilog
(`tools/xcheck_iverilog.py`). The netlist is emitted as structural Verilog, driven
with the identical stimulus, and every primary output is compared at every clock
edge with X-initialized 3-valued semantics.

## 3. Sequential reference kernel (`src/seqsim.cpp`)

A classic two-phase event-driven simulator. Pending events live in a calendar
queue (timing wheel) sized to the largest delay. Per-net state (value, old value,
projected value, step stamp) is packed into one 8-byte record. This kernel is the
speedup baseline, and it is deliberately lean.

## 4. Partitioning (`src/partition.cpp`)

An LP is a set of gates. A net driven in LP *a* and read in LP *b* becomes a
message channel *a → b*. Primary inputs and constants are never cut, because
every LP computes them. Five algorithms are provided, chosen to span the classic
design space studied in the parallel logic simulation literature:

| algorithm | idea | expected behaviour |
|---|---|---|
| `roundrobin` | gate *i* → LP *i mod k* | near-perfect balance, maximal communication (worst case) |
| `random` | hash of gate id | same, a common strawman |
| `dfs` | depth-first fan-in order from outputs/flops, cut into *k* equal chunks | preserves cone locality cheaply |
| `cone` | assign each flop/output fan-in cone to the LP with the most overlap under a 3% balance cap | the "cone partitioning" family |
| `multilevel` | METIS-style: heavy-edge-matching coarsening, BFS-growth initial partitions (best of 8), k-way greedy boundary refinement at every level | min-cut with balance |

`--weights activity` first runs a short sequential profile (default 50 cycles,
with a different stimulus seed than the measured run). It then weights each gate
by its evaluation count and each net by its transition count, so the partitioner
balances *work* and minimizes *message traffic* rather than structural cut size.

`hdlpdes partition` reports gates per LP, load imbalance, cut nets, remote
fan-out (Σ over nets of the number of remote reader LPs), and the
activity-weighted share of traffic that crosses LPs.

## 5. Time Warp kernel (`src/timewarp.cpp`)

### Logical processes

Each LP owns its gates and keeps a private copy of every net value it reads.
Its pending events come in two kinds:

* **Local events** (signals driven *and* read inside the LP, plus the LP's
  stimulus ticks) go in a timing wheel. They store only `{net, value, kind}` (8
  bytes); the send time is implicit: `ts − driver delay`, or `ts − H` for
  stimulus.
* **Messages** from other LPs go in a binary heap ordered by `(ts, id)`. Message
  ids encode `(source LP, sequence number)` and are used to match anti-messages.

An LP executes one *timestep* at a time (every event at its minimum pending
timestamp), with exactly the sequential semantics above.

### State saving and rollback

hdlpdes uses **incremental state saving**: every net-value change and every
projected-output change appends `{ts, net, kind, old, new, delay}` to an undo
log. For gate-level models this is far cheaper than periodic full checkpoints,
because a timestep touches a tiny fraction of the state.

A **straggler** (a message with `ts ≤ LVT`) or an anti-message for an
already-executed message triggers a rollback to time *t*:

1. Pop the undo log back to *t*, restoring values.
2. Discard unconsumed local events generated at or after *t* (the scan covers
   only the live wheel window).
3. Rebuild consumed local events that were generated before *t* but executed at
   or after *t* from the projection records still in the undo log, plus the
   stimulus tick if one falls in that range. Because local events are rebuilt
   instead of logged, a per-event processed list exists only for remote
   messages.
4. Return messages executed at or after *t* to the heap.
5. Cancel output messages sent at or after *t*: **aggressive** sends
   anti-messages immediately; **lazy** parks them, and if re-execution
   regenerates an identical message the original is kept (a "lazy hit") instead
   of sending anti + positive. Parked messages that are not regenerated once
   execution passes their send time are cancelled.

Anti-messages for not-yet-executed messages are annihilated through a cancelled-id
set checked on dequeue. Per sender-receiver pair, delivery is FIFO, so an
anti-message never overtakes its positive.

### Communication

Each LP has a mutex-protected inbox. Messages are batched per destination in an
outbox and flushed once per timestep or rollback, so one lock acquisition carries
a whole timestep's traffic. Threads poll their LPs' inboxes between timesteps.

### Scheduling and bounded optimism

LPs are assigned to worker threads round-robin (`lp mod threads`). With more LPs
than threads, each thread runs its LP with the lowest next timestamp first. An
**optimism window** (`--window-cycles`, default 4 clock cycles) stops an LP from
executing beyond GVT + window. This is the classic throttle against cascading
rollbacks and unbounded memory growth.

### GVT and fossil collection

Two algorithms are provided:

* **`--gvt-mode async`** (default): shared-memory GVT after Fujimoto & Hybinette
  (1997). Any thread can open a round. Each thread reports, at its next
  convenient point and without stopping, `min(pending events, inbox, lazily
  parked messages, timestamps of messages it sent since the round opened)`. The
  last reporter publishes GVT. Correctness relies on senders checking the round
  flag *after* inserting into the receiver's inbox, so every message is counted
  either in the receiver's inbox or in the sender's send-min.
* **`--gvt-mode sync`**: stop-the-world. All threads meet at a barrier, every
  in-flight message is then in some inbox, and GVT is the minimum over all LPs.
  It is simple and obviously correct, but every round stalls every thread.

A GVT round is requested every `--gvt-us` of wall time, or sooner when a thread
idles at the window edge. After each round, every LP fossil-collects undo records,
executed messages, and sent-message records below GVT (projection records are kept
for an extra `maxDelay` to support rollback step 3). Committed transitions are
folded into the signature at that point. Simulation ends once GVT ≥ end time.

## 6. Instrumentation

Per LP: events processed / rolled back / committed, timesteps, rollbacks (primary
from stragglers vs. secondary from anti-messages), total rollback distance,
messages and anti-messages sent and received, lazy-cancellation hits, gate
evaluations, peak undo / processed / sent-log sizes, and time spent in rollback.

Per thread: time in event execution, rollback, message receive, GVT/fossil
collection, and idle (window-blocked or starved).

Global: a GVT time series of (wall time, GVT, processed, rolled back, committed),
thinned to ≤400 points.

All of this is emitted with `--json`. `tools/bench.py` runs sweeps (scaling,
partitioner, cancellation, window, over-decomposition, GVT) with repetitions,
records the median, and checks every run's signature against the sequential
baseline. `tools/report.py` renders a self-contained HTML report.

## 7. RTL (word-level) simulation

### Front end and model

`tools/synth_word.sh` stops yosys at coarse-grain RTLIL: `proc; flatten; opt;
memory -nomap -nordff; wreduce; dffunmap`, with `async2sync` lowering asynchronous
resets. The result is about 40 cell types (`$add`, `$mux`, `$pmux`, `$eq`, `$shl`,
`$dff`, `$mem_v2`, …). `tools/yosys2wnet.py` turns every cell output into one net of up
to 64 bits; a cell input is an *operand*, a concatenation of net slices, so yosys's
arbitrary bit wiring needs no extra cells. A memory becomes an array of word nets,
driven by a MEMWR cell (with dynamic output address) and read by MEMRD cells; to the
kernel and the partitioner it is just more nets, so undo logging, rollback and
messages need nothing memory-specific (each word has its own undo records, and an LP
holding a read port of a remote memory receives word updates as ordinary messages).
Format: [NETLIST_FORMAT.md](NETLIST_FORMAT.md).

Both kernels are templates over a *model* (`src/model.h`): `GateModel` (1-bit,
3-valued, 8-byte net state) and `WordModel` (64-bit, 2-state). The model supplies the
net value type, cell evaluation (including the flop edge rule), stimulus and PO
dumps; the Time Warp machinery is shared unchanged. The gate-level kernels produce
bit-identical signatures and the same speed as before the refactor.

### Two schedules: delta cycles vs levelized LPs

* **event** (`--sched event`): every cell has a transport delay; with `--delay unit`
  each cell is one delta cycle, and virtual time is `phase · H + delta`. This is
  classic event-driven RTL semantics (like SAVANT/TyVIS on WARPED) and reuses the
  gate-level kernel as is. But an RTL LP then executes ~10 timesteps per clock
  phase with ~2 events each, so per-timestep Time Warp bookkeeping dominates.
* **levelized** (`--sched levelized`, the RTL default): combinational cells take zero
  time and are evaluated in topological level order *inside* a timestep (levels are
  computed per LP over its own cells; inputs from other LPs are sources). Only flops
  and MEMWR (clock-to-Q) and LP-boundary crossings take one delta. An LP executes
  1–3 timesteps per phase, and rollback granularity becomes a phase. The settled
  values are those of zero-delay RTL semantics. The delta at which a combinational
  net settles now depends on the partition, so the commit signature covers only
  register/memory transitions, which happen at edge + 1 in both schedules.

### Correctness oracle for RTL

Four independent checks, all automated:

1. RTL vs gate level (`tools/xcheck_rtl.py`): the word-level and gate-level netlists
   of the same Verilog, under identical stimulus, must give identical primary outputs
   at every rising edge (and the gate-level kernel is checked against Icarus).
2. RTL vs Verilator (`tools/verilator_ref.py xcheck`): same, against Verilator.
3. Event-driven vs levelized (`tools/test.py`): the register-transition signature of
   the delta-cycle sequential kernel must equal the levelized one.
4. Time Warp vs sequential: every parallel run must reproduce the levelized
   sequential kernel's register signature.

### RTL-specific optimizations

* **Timestep batching.** A worker runs up to 64 consecutive timesteps of one LP while
  its inbox stays empty and it remains the thread's earliest LP, amortizing clock
  reads, inbox polls and flow-control scans.
* **Straggler absorption** (`--absorb`, default on). If every reader of a remote net
  inside an LP is a flop data pin clocked by the global clock, the net's value is only
  observed at clock edges. A straggler with timestamp *t* on such a net is therefore
  re-timed to LVT + 1 instead of causing a rollback, provided LVT + 1 is still before
  the first sampling edge after *t*: the outcome is identical. Two ordering hazards
  must be handled for exactness, both found by the test sweep: (a) a later message on
  the same net whose timestamp falls between an absorbed message's true and re-timed
  times must not overtake it, so the absorbed message is moved forward to that
  timestamp (still before the edge); (b) under lazy cancellation a sender may
  legitimately send a message with an earlier timestamp after one with a later
  timestamp, so absorption is refused if any pending *or already executed* message on
  the same net would be overtaken.
* **Local optimism window** (`--lp-window C`, default off). Each LP publishes its next
  event time; an LP may run at most *C* clock cycles ahead of the slowest LP that feeds
  it. With *C* just under one cycle (`auto`), flop-boundary stragglers always arrive
  in time to be absorbed. This is a hybrid of Time Warp with conservative-style local
  windows.
* **Flop-aware partitioning** (`--flop-edge F`). The partitioner multiplies the
  weight of driver→flop-data edges by *F* < 1, so cuts prefer register inputs, where
  stragglers can be absorbed.

## 8. Known limitations and next steps

* **Shared memory only.** LPs talk through in-process inboxes. The LP/inbox
  boundary is the place to add a distributed transport (MPI or sockets, as in
  WARPED2's MPI mode); async GVT would then become Mattern's algorithm with
  colored messages.
* **Single-LP overhead.** Time Warp on one LP runs about 1.4–1.6× slower than the
  sequential kernel. The cost is mostly undo logging (about two 16-byte records
  per event) plus fossil collection. Options: compressing undo records to 8
  bytes, logging per timestep instead of per change, or a hybrid that saves state
  only for LPs that actually receive stragglers.
* **Event granularity.** Gate-level events cost tens of nanoseconds, so
  communication and rollback overheads must be very low to pay off. RTL LPs are
  coarser per event but have far fewer events per cycle; see section 7 and the
  README results. Dynamic load balancing and LP migration (WARPED2 also explored
  these) are not implemented.
* **Interpretation vs compilation.** hdlpdes interprets netlists; Verilator compiles
  RTL to C++ and is 10–100× faster single-threaded on these designs. A PDES layer
  over compiled per-partition code makes the RTL path competitive in absolute terms.
  It now exists as `tools/gsplit.py`.
* **No conservative kernel for the netlist models.** The compiled partitions run under a
  Chandy-Misra-Bryant runtime and have been compared with Time Warp there (ROADMAP,
  *Optimism on gated splits*). The interpreted models have only the optimistic kernel;
  gate delays would give a conservative one natural lookahead.
* The stimulus is random-vector. Real testbenches with behavioral stimulus would
  require a stimulus LP that sends messages.
