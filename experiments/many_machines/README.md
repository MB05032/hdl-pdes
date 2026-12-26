# One design on many machines: what may a wrong guess cost?

A model of prediction (optimistic synchronization) with 4 to 64 servers, and the traffic of a real multi-core design to feed it. What it says:
[docs/OPTIMISM.md](../../docs/OPTIMISM.md), *Many machines*. All output is in `results.txt`.

| file | purpose |
|---|---|
| `model.py` | the model: gain by the share of wrong guesses, and the largest share that still gives a gain |
| `programs.c`, `start.S`, `link.ld`, `image.py` | small programs for the four cores of OpenPiton 2x2, and the memory contents they start with |
| `gen_probe.py` | writes a test bench around the compiled design that logs what crosses the links between the tiles |
| `run.sh` | compiles programs and probe, runs them from cycle 60,000 to 160,000 and writes the logs |
| `traffic.py` | the logs as surprises per link, for three ways to guess |
| `replay.py` | replays the surprises: four cores on a server each, and 4 to 64 servers with 32 cores each |

The design is `piton4` from branch `autosplit` (`tools/gen_rtlmeter.py piton4`), compiled there by Verilator without threads. The probe reads its
internal registers by name, so another version of the design or of Verilator may need other names.

```
PITON=.../build/verilator/piton4_t1_v5055 VERILATOR_ROOT=... HEX=.../build/rtlmeter/piton4/program.hex ./run.sh LOGS
python3 traffic.py LOGS
python3 replay.py LOGS matmul sort copy spmv chase48 chase192 shared
python3 model.py
```

Runs are deterministic: a second build of everything gave the same logs, byte by byte (checked for the seven programs of the replays).

The replays charge 10% for predicting and nothing for restoring state. [rollback_cost](../rollback_cost/README.md) has measured both and
repeats them with those costs, a limit on running ahead, and servers with more work per cycle.
