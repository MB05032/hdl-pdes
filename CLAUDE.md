# hdl-pdes: machine time

README.md says how the tools are called, docs/ROADMAP.md what was measured and tried. This page is about using little of the
machine: builds, checks and benchmarks of chips take minutes to hours, and several people and agents share a few cores.

In the first month (4 cores, 16 GB, 1,631 jobs, 403 core-hours) jobs waited 335 hours for cores, and of the cores that the
steps of `autosplit.py` had reserved only half were at work. The rules below are what that would have needed.

## What the steps keep busy

| step | cores | memory |
|---|---|---|
| analysis of a split: the start of every `gsplit.py` command, nearly all of `autosplit.py build` | 1 | 2 to 4 GB for a chip, OpenPiton up to 12 GB |
| compiling partitions and monolithic models | all | up to 2.3 GB for each g++ |
| `autosplit.py search` | all | little |
| `xcheck` | one per thread of the split, then one for monolithic Verilator | little |
| `bench`, `profile`, `autosplit.py trace` and `measure` | one per thread, and nothing else may run | little |

## Rules

1. **Reserve what the step can use.** Three jobs, not one:

   ```sh
   export HDLPDES_NBAGATE=1; X="ot_eg inst:designs/specs/ot_eg_x4cp.json"
   computeq run --cpus 1 --mem 4G     -l "analyse x4cp" -- python3 tools/gsplit.py info $X     # keeps its decisions (rounds.json)
   computeq run --cpus 2-all --mem 6G -l "build x4cp"   -- python3 tools/gsplit.py xcheck $X 2000 --threads 1
   computeq run --exclusive           -l "bench x4cp"   -- python3 tools/gsplit.py bench $X --threads 4
   ```

   `computeq` is the CPU queue of the machine that this was written on. The order is right without one, too.
2. **"2 to all" cores, not 4.** A job that insists on all of them starts when the last of the others has ended. Until then the cores
   that are already free run empty (28 core-hours in the first month, exclusive jobs included), also for your own smaller jobs
   behind it: queue those first. Too much `--mem` has the same effect (22 core-hours).
3. **Build before an exclusive job.** `bench` and `profile` compile what is missing, with the whole machine waiting. All variants of
   a comparison belong in one job, in turns. When the two fastest runs agree within 1%, more runs change nothing.
4. **A CPU for every thread.** Waiting threads spin. With more threads than CPUs a run measures nothing and can take a hundred
   times as long.
5. **Small designs first.** `clkgate`, `clksoc` and `mdsoc_2x2` show in a minute whether a change of the tools is right; Earl Grey, C910
   and OpenPiton take minutes to hours. The whole regression (`test.py --split --gated --random`) once, before the merge. More random
   designs (`fuzz.py`) if the change is about cuts or the gate.
6. **Collect edits before a large build.** An edit of `nbagate.py` or `regroup.py` compiles every gated partition again. An edit of
   `gsplit.py` makes `autosplit.py build` merge units from the start (C910: more than an hour).
7. **Keep `build/`.** Compiling the monolithic models has taken 14 core-hours so far. They don't belong in a temporary directory, and
   to start a split from nothing it is enough to delete `build/gsplit/DESIGN/SPLIT`.
8. **Long jobs save what they have.** A job ends with the session that started it, and 27 core-hours were lost that way. Scripts
   write every result when it is there, and skip what is there.
9. **Look at what the job used** (`time`, or the queue's own report) and ask for that the next time.

Setup: ccache's limit of 5 GB is too small here. The precompiled headers of Verilator's models fill it, and only one compiler call
in five finds its result. `ccache --max-size 30G`.
