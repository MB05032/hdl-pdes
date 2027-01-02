# Time Warp prototype for compiled partitions

A runtime that lets the partitions of `tools/gsplit.py` run ahead on *predicted* boundary messages and roll back when a prediction
was wrong. It is an experiment, not a mode of the tool. What it is worth: [docs/OPTIMISM.md](../../docs/OPTIMISM.md).

## How it works

- A partition runs ahead of global virtual time (GVT) by at most `TW_W` cycles. Missing inputs are predicted from their history: a
  table per channel, keyed by the last few values and how long they lasted.
- With `TW_LOCAL=1`, called "prediction" in the document, only messages from another machine are predicted. Messages from the same
  machine are waited for, as the tool does.
- State saving uses the bitmap that change gating already keeps: the changed 32-byte blocks go to an undo log. Memory writes are
  logged at the write.
- Outputs are sent before they are certain. After a rollback only the messages that differ are sent again. If a partner still
  computes with an outdated message, its replies are ignored in favour of the prediction until it acknowledges the correction.
- With `TW_NET=1`, partitions on different machines share nothing but one TCP connection per pair. Sender and receiver run the same
  predictor, so a message that the receiver has already predicted can wait and travel in a batch.

"Machines" are groups of threads on one computer. TCP runs over loopback in a private network namespace with a `netem` delay. Faster
links are emulated in shared memory: a message becomes visible after the delay, and its changed values occupy a 1 Gbit/s wire.

## Files

| file | purpose |
|---|---|
| `analyse.py` | analyses and builds a split once and saves what the generator needs |
| `twgen.py`, `tw_core.h` | generator and runtime: write `Vtw` (can predict), `Vtw0` (plain models, can only wait) and `Vsplit` (the tool's own runtime) |
| `hookmodel.py`, `memw.py`, `tw_hooks.h` | copies of the generated models that report changed blocks and memory writes |
| `build.sh`, `bench.py`, `tables.py` | build, measure, and print the tables of the document |
| `specs/` | splits measured here that are not in `designs/specs/` |
| `data/` | results: one JSON record per configuration, times in µs per simulated cycle |
| `replay.patch` | for `tools/autosplit.cpp` on branch `autosplit` (a5fa7a2): machines (`M`), link delay (`lat2`, TSC cycles) and perfect prediction (`opt=1` everywhere, `opt=2` between machines, `save` = cost of saving state) in the replay |

## Running it

```sh
export HDLPDES_VERILATOR=/path/to/verilator          # 5.050 or later
experiments/time_warp/build.sh x4ap x4cp rocket      # Earl Grey's analysis takes 15-40 min per split
python3 experiments/time_warp/bench.py earlgrey quick   # functional test, a few minutes
python3 experiments/time_warp/bench.py earlgrey      # about an hour, alone on the machine; appends to data/
python3 experiments/time_warp/tables.py
```

The generator uses internals of `tools/gsplit.py` as they are at commit 6670521. The automatic partitioner has changed them since, and the
prototype was not moved along: check that commit out to run it (`git worktree add ../tw 6670521`).

The designs come from the main README (*OpenTitan Earl Grey*, *Rocket Chip*). `bench.py` needs unprivileged user namespaces, `ip`
and `tc`.

Settings (environment): `TW_W` window in cycles (0: wait for everything), `TW_LOCAL`, `TW_MACH=0011` machine of each partition,
`TW_THR=0011` thread of each partition, `TW_LAT_US` and `TW_GBPS` emulated link, `TW_NET` TCP, `TW_FLUSH` cycles between frames,
`TW_RX_US` time between socket polls, `TW_DIL` slows all model work down (a larger design), `TW_FROM` first measured cycle, `TW_HASH`
prints a hash of the final state of each partition, `TW_STATS` prints counters. `HDLPDES_NBAGATE=1,1,1,0` gates partitions 0-2.
`HDLPDES_TMAP` in some records is `TW_THR` for the tool's runtime, which was patched for those runs.

## Exactness

All runs of the prototype on one split and length, waiting or predicting, over any link, have to end in the same state hash.
`bench.py` checks that after every set, and all sets in `earlgrey.jsonl` and `rocket.jsonl` passed. The splits themselves were
compared with monolithic Verilator: x4cp and x4ap over 400,000 cycles on five workloads (2026-12-21), the Rocket split over 20,000
cycles.

`data/dies.jsonl`, `data/replays.jsonl` and the Earl Grey records with a `cores` field came from one-off scripts.
