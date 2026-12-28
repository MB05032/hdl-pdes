# What a rollback costs when a partition is large

Prediction (optimistic synchronization) has to save the state that a cycle changes, and to put it back after a wrong guess. This experiment
measures both on compiled designs, with models far larger than the caches, and estimates what they mean for a server that works through 64 GB
per simulated cycle. What came out: [docs/OPTIMISM.md](../../docs/OPTIMISM.md), *Large partitions*. All output is in `results.txt`.

| file | purpose |
|---|---|
| `gen_probe.py`, `probe.h` | a test bench around a design that Verilator compiled as one model: what changes per cycle, and the time to compute, save and restore it |
| `fork.cpp` | the same from outside: a checkpoint with `fork()` |
| `build.sh`, `run.sh` | build the probes, save a state of every design past its start, and measure |
| `data/` | the measurements, one JSON record per line; `run` names design, program and variant. Times in µs per copy and cycle |
| `estimate.py` | the tables: measurements, the server with 64 GB, and the replays of [many_machines](../many_machines/README.md) with these costs |

How a model becomes large: many copies of the design run in lock step, each at another moment of its run. With `own_code` every copy also has
machine code of its own, a clone of the program image at another address, as in a large flat design. Four threads share the copies.

What is timed, always for 8 cycles, after which everything goes back and a hash is compared (`wrong` has to be 0):

- `fwd`: computing alone. `early`, `stream`: the same, and the old values of the blocks that will change are logged first (`stream`: past the
  caches). Which blocks change is known from an earlier run, so this is the least that saving can cost.
- `second`: the way of the [Time Warp prototype](../time_warp/README.md): after the cycle the old values come from a second copy of the state.
- `cold`: logging alone, with the state in memory. `undo`, `undo_second`: restoring a cycle. `scan`: comparing the whole state.

`_gated` is the same design with the change gate of `tools/nbagate.py`, always on. The designs come from branch `autosplit`
(`tools/gen_rtlmeter.py`, `tools/gen_ot.py`). Their models have to be compiled by Verilator without threads.

```
export AUTO=/path/to/autosplit VERILATOR_ROOT=... VERILATOR=... IMAGES=LOGS WL=...        # LOGS: output of ../many_machines/run.sh
computeq run --cpus 2-all --mem 6G -- ./build.sh OUT
computeq run -- ./run.sh OUT states
computeq run -- ./run.sh OUT share
computeq run --exclusive --mem 9G -- ./run.sh OUT time
computeq run -- python3 estimate.py LOGS > results.txt
```

The probes evaluate exactly like Verilator's own loop: no byte of the state differs after 6,000 to 20,000 cycles, for all designs, with and
without the gate.
