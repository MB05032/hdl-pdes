# What optimism is worth

Assessment of 2026-12-22 to 26, by measurement; only the parts on many machines and on large partitions
are models, fed with measured traffic and costs. *Prediction* here means optimistic synchronization: a
partition guesses a boundary message that has not arrived, runs ahead, and rolls back if the guess was
wrong. *Waiting* is the conservative runtime of `tools/gsplit.py`.

## Verdict

**Inside one machine: nothing.** The waiting runtime is 10–39% faster on Earl Grey with four cores. In
replays of six other designs even perfect prediction gains at most 9% with two to four cores.

**Between two machines: up to 1.5×, but only where the link is slow for the design.** One ratio decides:
the time that one machine needs per simulated cycle, divided by the one-way delay of the link. The table
shows how much faster prediction is than the *best alternative*, which is either two machines that wait
or one machine alone.

| ratio | Earl Grey `base` | Earl Grey `crypto` | Rocket |
|---|---|---|---|
| below 1 | 1.28× | 0.78× | 0.85× |
| 1 to 10 | 1.41–1.50× | 1.18–1.28× | 0.88–1.05× |
| 10 to 30 | 1.17–1.46× | 0.94–1.10× | 0.89–1.04× |
| above 30 | 1.06–1.29× | 0.92–0.98× | 0.85× |

- Below 10, the second machine brings little or nothing without prediction.
- Above 30, most of the delay hides behind the computing. Prediction gains 6–29% on `base`. On `crypto`,
  where it guesses wrong more often, it loses 2–8%.
- Designs big enough to need a second machine take hundreds of µs per cycle, for example about 350 µs for
  a XiangShan-size core on 8 threads (estimated from [GSIM](https://arxiv.org/html/2508.02236v1)). Over
  plain TCP they sit between 1 and 30, on a 6 µs link above 30.

**A faster link is the better first step.** Speed relative to one machine with two cores, for a design of
1 / 4 / 16 times Earl Grey's size on two such machines:

|  | `base` | `crypto` |
|---|---|---|
| TCP, waiting | 0.20 / 0.60 / 1.00 | 0.23 / 0.69 / 1.23 |
| TCP, prediction | 1.28 / 1.41 / 1.46 | 0.78 / 1.19 / 1.36 |
| 11 µs link, waiting | 0.76 / 1.30 / 1.56 | 0.85 / 1.45 / 1.65 |
| 11 µs link, prediction | 1.45 / 1.72 / 1.76 | 1.28 / 1.46 / 1.55 |
| 6 µs link, waiting | 1.00 / 1.38 / 1.59 | 1.11 / 1.54 / 1.66 |
| 6 µs link, prediction | 1.50 / 1.78 / 1.68 | 1.31 / 1.51 / 1.58 |

For the larger designs the 6 µs link alone brings 1.38–1.66×, prediction over TCP alone 1.19–1.46×. The
link helps every workload and needs no rollback.

**Many machines: only if a wrong guess holds up no more than what it reaches.** Take a server chip over
TCP, on 16 or 64 servers. With dozens of cores per server something unexpected arrives in most cycles, as
soon as the code misses its caches. The prototype's way, where a wrong guess holds up the whole server,
then gains nothing. If only the core that it reaches had to redo its work, prediction would be 1.2–1.4×
and 1.3–2.0× faster than waiting. A 6 µs link without prediction gives 1.6× and 3.2×. See
[Many machines](#many-machines).

**Large partitions: nothing.** The gains above belong to a chip that one server could simulate in 1 ms
per cycle, which is about 0.6 GB of model memory. A server that works through 64 GB needs about 0.1 s per
cycle, and waiting for a TCP link adds 0.07–0.2 ms to that. Saving state costs 1–6 ms, even if no guess is
ever wrong. From about 1 ms of work per server and cycle on, prediction with the measured traffic is
0.95–1.07× as fast as waiting. See [Large partitions](#large-partitions).

**So:** do not build prediction into the tool now. If a second machine is wanted, get the delay down and
use the waiting runtime. It breaks even at a one-way delay of about a tenth of the design's time per
cycle, and has most of its gain (1.4–1.5×) at a thirtieth. For 350 µs per cycle that is about 12 µs,
which a lean driver on a gigabit card reaches. Prediction is the second step, for links where that is
impossible. The prototype stays in `experiments/time_warp/`.

## How it was measured

- One 4-core computer (i5-3450) plays two machines with two cores each. TCP is real, over loopback, with
  a `netem` delay. Faster links are emulated in shared memory: a message becomes visible after the delay
  and occupies a 1 Gbit/s wire.
- Earl Grey from cycle 150,000 on (after boot), two splits (x4ap and x4cp), change-gated partitions. Each
  number is the mean of two runs of the faster split. Runs disturbed by other processes were repeated.
- Prediction is a Time Warp prototype in its best variant: it predicts messages from the other machine
  and waits for messages from its own.
- "One machine" is the faster of the same splits on two cores, with the best assignment of partitions to
  cores that was tried. At the original size it uses the tool's own runtime, which is faster than the
  prototype's.
- "4 times the size" means that every evaluation, checkpoint and rollback takes four times as long.
  Messages stay the same.
- All runs of a split end in the same model state, whichever way they synchronize.

What the delays stand for:

| one-way delay | link |
|---|---|
| 2 µs | RDMA cards through a switch ([VMware measured 1.96 µs](https://www.vmware.com/content/dam/digitalmarketing/vmware/en/pdf/techpaper/performance/infiniband-roce-directpathio-vsphere7-perf.pdf)) |
| 6 µs | a lean driver on ordinary gigabit cards, direct cable ([GAMMA](https://web.archive.org/web/2010/http://www.disi.unige.it/project/gamma/): 6.1 µs) |
| 11 µs | the same through a switch (GAMMA: 10.8 µs) |
| 50 µs | TCP on an untuned kernel. The TCP path itself adds about 15 µs, so the ratios count 65 µs |

## Earl Grey on two machines

µs per simulated cycle, and in brackets the speed relative to one machine. *Value* is the time of the
best alternative over the time with prediction.

At the original size (one machine: `base` 44.9 µs, `crypto` 53.1 µs):

| link | `base`: waiting | prediction | value | `crypto`: waiting | prediction | value |
|---|---|---|---|---|---|---|
| none | 32.9 (1.37×) | 28.9 (1.56×) | 1.14× | 36.6 (1.45×) | 38.8 (1.37×) | 0.94× |
| 2 µs | 34.7 (1.29×) | 29.8 (1.51×) | 1.17× | 37.9 (1.40×) | 40.2 (1.32×) | 0.94× |
| 6 µs, 1 Gbit/s | 45.0 (1.00×) | 29.9 (1.50×) | 1.50× | 48.0 (1.11×) | 40.5 (1.31×) | 1.18× |
| 11 µs, 1 Gbit/s | 58.9 (0.76×) | 31.0 (1.45×) | 1.45× | 62.7 (0.85×) | 41.4 (1.28×) | 1.28× |
| TCP + 50 µs | 224.1 (0.20×) | 35.0 (1.28×) | 1.28× | 230.6 (0.23×) | 67.7 (0.78×) | 0.78× |

At 4 times the size (one machine: `base` 182.2 µs, `crypto` 213.9 µs):

| link | `base`: waiting | prediction | value | `crypto`: waiting | prediction | value |
|---|---|---|---|---|---|---|
| none | 112 (1.62×) | 102 (1.78×) | 1.10× | 133 (1.60×) | 141 (1.52×) | 0.95× |
| 2 µs | 121 (1.50×) | 106 (1.71×) | 1.14× | 134 (1.60×) | 146 (1.46×) | 0.92× |
| 6 µs, 1 Gbit/s | 132 (1.38×) | 102 (1.78×) | 1.29× | 139 (1.54×) | 142 (1.51×) | 0.98× |
| 11 µs, 1 Gbit/s | 140 (1.30×) | 106 (1.72×) | 1.32× | 148 (1.45×) | 146 (1.46×) | 1.01× |
| TCP + 50 µs | 304 (0.60×) | 129 (1.41×) | 1.41× | 311 (0.69×) | 180 (1.19×) | 1.19× |

At 16 times the size (one machine: `base` 716.5 µs, `crypto` 883.4 µs):

| link | `base`: waiting | prediction | value | `crypto`: waiting | prediction | value |
|---|---|---|---|---|---|---|
| none | 465 (1.54×) | 431 (1.66×) | 1.08× | 535 (1.65×) | 556 (1.59×) | 0.96× |
| 2 µs | 445 (1.61×) | 405 (1.77×) | 1.10× | 527 (1.68×) | 562 (1.57×) | 0.94× |
| 6 µs, 1 Gbit/s | 451 (1.59×) | 425 (1.68×) | 1.06× | 533 (1.66×) | 559 (1.58×) | 0.95× |
| 11 µs, 1 Gbit/s | 460 (1.56×) | 408 (1.76×) | 1.13× | 536 (1.65×) | 569 (1.55×) | 0.94× |
| TCP + 50 µs | 719 (1.00×) | 491 (1.46×) | 1.46× | 717 (1.23×) | 652 (1.36×) | 1.10× |

- Prediction hardly depends on the delay as long as it guesses well. On `crypto` over TCP it loses to one
  machine at the original size, because every wrong guess costs a round trip.
- Earl Grey itself does not need two machines. One 4-core machine runs it in 26.7 µs (`base`) and 34.6 µs
  (`crypto`), faster than two 2-core machines with prediction and a 6 µs link.

All five workloads at the original size over TCP, in thousand cycles/s (cycles 150,000–300,000):

| workload | one machine, 2 cores | two machines, prediction, 50 µs | 270 µs | one machine, 4 cores |
|---|---|---|---|---|
| `base` | 22.8 | 28.1 (1.23×) | 27.9 (1.22×) | 37.4 |
| `cpu` | 24.7 | 28.9 (1.17×) | 29.3 (1.19×) | 42.2 |
| `crypto` | 18.0 | 13.6 (0.76×) | 8.6 (0.48×) | 28.9 |
| `periph` | 22.9 | 26.1 (1.14×) | 22.4 (0.98×) | 36.4 |
| `idle` | 59.7 | 57.8 (0.97×) | 60.1 (1.01×) | 87.8 |

## Why one ratio decides

T is the time per cycle on one machine, L the one-way delay.

- Two machines need about 0.65 · T for the computing (Earl Grey: 0.61–0.73).
- Waiting adds up to 3 · L, because a cycle crosses the link three times. Part of that hides behind the
  computing. So the second machine starts to pay at T ≈ 10 · L.
- Prediction removes the L term and changes the computing part by −12% to +6%. (It can gain there because
  it also hides imbalance between the machines.)

So the value peaks where one machine and waiting are equally fast, at a ratio of about 10, and the peak
is 1 / 0.65 ≈ 1.5. It cannot be much higher, because switching the second machine off is always possible.
More machines raise that ceiling, see [Many machines](#many-machines). In the only run with four (one
core each, TCP, every message predicted) they were slower than one machine with two cores: 17.1k against
22.8k cycles/s.

## Rocket

| size | one machine | link | waiting | prediction | value |
|---|---|---|---|---|---|
| 1× | 14.1 | 2 µs | 12.2 (1.16×) | 13.9 (1.01×) | 0.88× |
| 1× | 14.1 | 6 µs, 1 Gbit/s | 16.2 (0.87×) | 13.4 (1.05×) | 1.05× |
| 1× | 14.1 | 11 µs, 1 Gbit/s | 28.5 (0.49×) | 13.9 (1.01×) | 1.01× |
| 1× | 14.1 | TCP + 50 µs | 126.4 (0.11×) | 16.5 (0.85×) | 0.85× |
| 8× | 113.0 | 6 µs, 1 Gbit/s | 89 (1.27×) | 100 (1.12×) | 0.89× |
| 8× | 113.0 | TCP + 50 µs | 159 (0.71×) | 110 (1.03×) | 1.03× |
| 64× | 945.7 | 6 µs, 1 Gbit/s | 747 (1.27×) | 879 (1.08×) | 0.85× |
| 64× | 945.7 | TCP + 50 µs | 928 (1.02×) | 893 (1.06×) | 1.04× |

In this hand-made split one partition holds everything outside the four tiles. A second machine brings
1.3× at best, so prediction has little to win.

The automatic partitioner (`tools/autosplit.py`, an early version) balances Rocket much better: 6.9 µs per cycle on two
cores and 3.6 µs on four. That split was not run on two machines. A replay with perfect prediction gives
1.6× over the best alternative at 2 µs and 2.2× from 6 µs on. With the overhead seen above, 1.4–1.7× is
more likely (an estimate). A design this fast is in the range where waiting is no option.

## Dies with declared lookahead

Four dies (`mdsoc_4x2`), one per machine, over TCP. If the latency of the die-to-die link is declared as
lookahead, waiting costs one delay per 4 or 16 cycles instead of several per cycle. Cycles/s:

| added delay | no lookahead | lookahead 4 | lookahead 16 | predicted |
|---|---|---|---|---|
| 0 µs | 7,304 | 33,086 | 109,254 | 176,336 |
| 50 µs | 10,456 | 34,491 | 76,758 | 173,702 |
| 200 µs | 3,896 | 10,882 | 48,281 | 165,700 |
| 1000 µs | 681 | 3,589 | 10,194 | 121,610 |

Prediction is faster here, but one machine simulates this small design at about 1M cycles/s, so no method
pays. Waiting costs about delay / lookahead per cycle, for example 3 µs with 16 cycles of lookahead at 50
µs. That is a few percent for dies big enough to deserve a machine each. At such boundaries prediction
has little left to win.

## Many machines

A second machine can at most halve the time, which caps the value above. More machines shrink the share
of each, but not the delay: waiting never gets below one delay per cycle, or three with Earl Grey's
split. This section is a **model**. It assumes that one server alone needs 1 ms per cycle (a guess for a
chip like an EPYC or a Xeon; it stands for about 0.6 GB of model memory), that the work divides evenly,
and that predicting costs 10%. If each server has far more to do than that, the next section applies.

**How often may a guess be wrong?** Largest share of cycles, per link and direction, over TCP with 65 µs
one way, if a wrong guess holds up its whole server and costs all crossings of its cycle:

| gain over waiting | 3× | 2× | 1.5× | 1.2× | none |
|---|---|---|---|---|---|
| three crossings per cycle, 16 servers | 1.6% | 7.3% | 15% | 24% | 56% |
| three crossings per cycle, 64 servers | 4.6% | 8.5% | 13% | 20% | 57% |
| one crossing per cycle, 16 servers | – | – | 5.7% | 20% | 52% |
| one crossing per cycle, 64 servers | 2.3% | 6.7% | 12% | 20% | 57% |

**How often is it wrong?** Measured inside OpenPiton with 2×2 RV64 cores (`piton4` on branch
`autosplit`), whose cores exchange data over a mesh of routers. A cut there crosses the link once per
cycle. The guess is that nothing comes, over 100,000 cycles:

| all four cores run | requests per core and 1000 cycles | wrong, per link between two cores | not counting credits |
|---|---|---|---|
| Dhrystone, or a hash over 4 KB | 0 | 0% | 0% |
| seven loops that miss the caches | 7–38 | 14–24% | 7–13% |

The seven are a matrix product, a sort, a copy, a sparse matrix, two pointer chases and shared counters.
About half of the surprises are credits, the answers of the flow control. They come a fixed 2 or 3 cycles
after 67–89% of the data, so a better guess can catch most of them.

**What follows with 32 cores per server.** A link between two servers then bundles 4 to 8 links between
cores, and a guess for all of them is wrong in 45–90% of the cycles. Replays with the measured traffic on
every link, speed relative to waiting over TCP. Cores of one server surprise each other as well, but
without the delay:

|  | 16 servers | 64 servers |
|---|---|---|
| nothing crosses (code in the caches) | 2.0× | 4.7× |
| a wrong guess holds up the whole server | 0.96–0.98× | 0.98–0.99× |
| it holds up only the core that it reaches | 1.2–1.4× | 1.3–2.0× |
| the same, credits guessed after a fixed time | 1.2–1.5× | 1.4–2.5× |
| the same, all credits guessed right | 1.5–1.7× | 2.4–3.3× |
| waiting, but over a 6 µs link | 1.6× | 3.2× |

- The prototype holds up the whole server, because partitions of one machine wait for each other. It can
  predict their messages too, but that has only been tried on small designs, where it cost time.
- Confining the damage matters more here than a better predictor.
- The faster link still comes first. What prediction adds on top of it, with damage confined to a core:
  nothing for the seven loops and 1.2× for code in the caches at 16 servers, 1.1–1.2× and 1.5× at 64.
- With one server per die, waiting wins, see above.

What the model leaves out:

- OpenPiton's cores have 8 KB of private cache. Server cores have 1 to 2 MB and send less for the same
  code. On a larger mesh, on the other hand, every link carries the traffic of more cores.
- The traffic of the larger mesh is made of copies of the measured links, shifted in time. On 2×2 cores
  such copies give up to 20% more gain than the logged order.
- Every simulated core has a host core of its own.
- Restoring state is free here. The costs measured since (3% for saving, 3% for undoing, and at most 16
  cycles of running ahead) change little: 2.0× and 4.7× become 1.9× and 4.3×, 1.2–1.4× and 1.3–2.0×
  become 1.2–1.5× and 1.3–1.9×.

## Large partitions

What does a rollback cost if every server holds a partition of 64 GB, for example one die of a chiplet
design? Measured on the computer above with models far larger than its caches: up to 1092 copies of a
compiled design, each with machine code of its own and at another moment of its run, 5.9 GB in total. From
512 copies on, the costs per copy no longer change, so they can be scaled up.

| | changes per cycle, share of the memory in use | saving it | undoing a cycle |
|---|---|---|---|
| OpenPiton 2×2, Dhrystone | 0.64% | 4–5% | 3% |
| C910 with two cores | 0.19% | 1–2% | 0.6% |
| Earl Grey, `base` | 0.11% | 0.9% | 0.4% |
| OpenPiton, change-gated | 0.73% | 5–6% | 4% |
| Earl Grey, change-gated | 0.19% | 3% | 1% |

Saving and undoing are shares of the time that a cycle takes. Saving is done as in the prototype, with a
second copy of the state. The least it can cost is 0–2%, if the simulator knows in advance what will
change and only logs the old values. Both need a simulator that knows what changes, as the change gate
does. Comparing the whole state instead takes 0.9 to 3 times as long as the cycle itself.

So rolling back is cheap next to computing. The size of the partition is what ends the gain. A server chip
with twelve channels of DDR5-6000 has 22.5 times the memory bandwidth of that computer. If it works
through 64 GB per cycle, the time per cycle becomes (an estimate):

| | ms per cycle |
|---|---|
| computing | 80–120 |
| waiting for the link, one to three crossings of 65 µs | 0.07–0.2 |
| saving state, even if no guess is wrong | 1–6 |
| undoing one cycle | 0.5–4 |
| repeating it | up to 80–120 |

The delay of the link stays the same while everything else grows with the partition. As soon as a server
works through more than 1 to 4 GB per cycle, saving costs more than the crossing that it is meant to hide.
The replays of the last section with these costs, 16 servers and one crossing per cycle, speed relative to
waiting over TCP:

| work per server and cycle | no guess is wrong | a wrong one holds up a core | the whole server |
|---|---|---|---|
| 0.025 ms (15 MB) | 3.2× | 1.3–1.9× | 0.96–0.97× |
| 0.06 ms (40 MB) | 1.9× | 1.2–1.5× | 0.97–1.00× |
| 0.25 ms (150 MB) | 1.3× | 1.06–1.11× | 0.98–1.00× |
| 1 ms (0.6 GB) | 1.17× | 1.00–1.02× | 0.97–0.98× |
| 100 ms (60 GB) | 1.16× | 0.99–1.02× | 0.97× |

With 64 servers the last two rows are 1.2×, 1.03–1.07× and 0.97–0.98×.

- What is left at the end has nothing to do with the link. It comes from load that shifts between the
  servers, which the model lets vary by 20% for 50 cycles at a time. If it varies by 5%, 1.16× becomes
  1.04×. Over 50 cycles the time per cycle of the designs above varies by 0.2–1.1%, with change gating by
  0.3–9%. A partition with many cores averages that out further.
- Links between dies take several cycles anyway. With four of them declared as lookahead, the waiting
  runtime evens out most of that load itself, and 1.16× becomes 1.05×. For small partitions that also
  hides the link: 1.9× at 0.06 ms becomes 1.07×.
- It does not take 64 GB per cycle. An activity-driven simulator touches only a part of its memory, but
  below 1 ms per cycle it would have to be less than 1%. A commercial simulator on a complete SoC needs
  about 3–7 ms per cycle (medians in [a study at Google](https://arxiv.org/abs/2610.27356): 2.9 ms
  simulated, 5.6 hours of processor time, clocks of 1–2 GHz).
- Saving only every 16 cycles writes 4 to 11 times less, but a wrong guess then repeats up to 16 cycles.
- Nobody may run more than 16 cycles ahead here. Without a limit, rollbacks set off further rollbacks, and
  with 64 servers the last row falls to 0.2–1.0× where a wrong guess holds up a core.
- A simulator that cannot be changed has to be saved from outside. `fork()` takes about 14 ms per GB, plus
  2.3 µs for every page of 4 KB that changes afterwards. For 64 GB that is 1.5–2.4 s per checkpoint.
- With three crossings per cycle the table holds for three times the work, over a 6 µs link for a tenth.

What this leaves out: no server and no model of that size was measured. Server chips reach a smaller share
of their nominal bandwidth than the 92% of the computer used here (an EPYC 9005
[about 450 of 576 GB/s](https://heise.de/-9976883)), which makes the cycle longer and the link even less
important. If all copies of a core share their machine code, which Verilator does not do in a flat design,
64 GB of state take about 350 ms per cycle. Saving then costs 8% of that and undoing 9%.

## One machine

- On four cores the tool's runtime needs 26.7 µs per cycle (`base`) and 34.6 µs (`crypto`). The prototype
  needs 28.9 and 38.8 µs if it predicts only the messages between two pairs of cores, and a little more
  if it predicts all of them.
- Within the prototype, predicting between two pairs of cores is 8–14% faster than waiting on `base` and
  4–6% slower on `crypto`. That may deserve another look on a computer with two sockets.
- Replays of six designs with *perfect* prediction and 6% for state saving, speed relative to waiting, by
  number of cores:

| design | 2 | 4 | 8 | 16 |
|---|---|---|---|---|
| rocket_s4 | 0.99 | 1.01 | 1.18 | 1.13 |
| clksoc_c8 | 0.99 | 1.09 | 1.12 | 1.15 |
| mdsoc_4x2 | 0.98 | 0.99 | 1.02 | 1.02 |
| picorv32_mc4 | 1.00 | 0.97 | 0.97 | 0.97 |
| mesh16 | 0.96 | 0.97 | 0.99 | 0.97 |
| systolic16 | 0.96 | 1.06 | 1.02 | 1.02 |

## Alternatives that remove the same waiting

- **More cores in one machine.** At the original size, two more cores in the same machine beat a second
  machine with two cores in every run. For larger designs the two are about equal.
- **A faster link.** Lean drivers on ordinary gigabit cards have reached 6 µs, RDMA cards reach 2 µs.
- **One crossing per cycle instead of three.** [RepCut](https://escholarship.org/uc/item/1345b80b) copies
  the logic of combinational paths into both sides and always gets there, with less than 25% extra logic
  for up to 24 partitions. Our tools can only copy whole units. With one crossing, the waiting runtime
  could stand about three times the delay (an estimate).
- **Cuts at die boundaries**, see above.

## What prediction would cost

- Each partition keeps a second copy of its state and an undo log, and the generated models must log
  their memory writes. That ties the runtime to the shape of Verilator's output. For a partition of 64 GB
  the copy takes 3–20 GB more, and the log 0.1–0.5 GB per cycle of running ahead.
- `$display`, DPI calls and waveforms have to wait until the cycle can no longer be rolled back.
- The speed depends on the workload, and it can fall below one machine.

## Limits

- **No run on two real computers.** The emulated fast links cost no processor time. A real driver costs
  about 1 µs per message (an estimate).
- Both machines share one computer's memory and L3 cache. Two copies of the one-machine run slow each
  other down by 3% (`base`) and 9% (`crypto`), so real machines would do a little better than shown.
- The one-machine run puts a split made for four cores on two. Judged by the best one-core program, a
  split made for two cores could be up to 17% faster. All speeds relative to one machine would drop by
  that much, and so would the value of prediction at ratios below 10. At 16 times the size only one
  assignment of partitions to cores was measured. On `crypto` another one was 6% faster at 4 times the
  size.
- The prototype's runtime is 13–15% slower than the tool's at the original size. That counts against both
  waiting and prediction.
- Larger designs are emulated by slowing the models down. A real one also has wider cuts and other
  activity.
- The same configuration differs by up to 5% between sessions, and prediction on `crypto` over TCP by up
  to 15%. TCP window and frame size were chosen from a handful of settings per size.
- Two workloads of one design, and Rocket. Everything measured is for two machines.

## What would change the verdict

- The delay stays above a tenth of the design's time per cycle, for example because only plain TCP is
  available.
- A design with short cycles and a balanced split, such as Rocket with the automatic partitioner, has to
  run on two machines.
- 16 or more machines work on one design, each has well under 1 ms of work per cycle, only a slow link is
  available, and rollback can be confined to the part that a wrong guess reaches, see
  [Many machines](#many-machines).

The next useful measurement needs two real computers: first the one-way delay between them, then the
waiting runtime on a design whose ratio is above 10.

## Reproduce

[experiments/time_warp/README.md](../experiments/time_warp/README.md) describes the prototype. All
results are in `experiments/time_warp/data/`, and `tables.py` prints the tables above from them.
[experiments/many_machines/README.md](../experiments/many_machines/README.md) has the model, the traffic
logger and the replays of the section on many machines, with their output in `results.txt`.
[experiments/rollback_cost/README.md](../experiments/rollback_cost/README.md) has the measurements and the
estimate for large partitions.
