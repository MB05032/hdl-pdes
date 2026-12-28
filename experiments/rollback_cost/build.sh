#!/bin/bash
# Compiles everything into OUT: build.sh OUT (under computeq, --cpus 2-all; 25 min on four cores for the gated models, a minute for the rest)
# Needs branch autosplit with its designs (AUTO: that checkout), piton4, ot_eg and c910 compiled there by tools/vrun.py without threads
# (build/verilator/*_t1*), and VERILATOR_ROOT and VERILATOR of the Verilator that made them.
set -e
cd "$(dirname "$0")"
out=$(realpath -m "$1"); mkdir -p "$out"
g++ -O2 -std=gnu++20 -o "$out/fork" fork.cpp -lpthread
probe() {                                    # DESIGN MODEL_DIR NAME
  python3 -B gen_probe.py $1 "$2" "$out/$3.cpp"
  g++ -O2 -std=gnu++20 -w -march=native -I. -I"$2" -I"$VERILATOR_ROOT/include" -I"$VERILATOR_ROOT/include/vltstd" "$out/$3.cpp" \
    "$2/V$1__ALL.a" "$2/verilated.o" "$2/verilated_threads.o" -o "$out/$3" -Wl,-z,now -lpthread -latomic -ldl
}
gated() {                                    # DESIGN SOURCE...: the whole design as one model with the project's change gate
  d=$1; shift; md=$out/model_$d
  if [ ! -e "$md/V${d}__ALL.a" ]; then       # (without -j: that groups the classes differently, and the gate then finds nothing)
    "$VERILATOR" --cc -O3 -fno-inline-cfuncs --x-assign fast --x-initial fast --noassert -Wno-fatal -Wno-lint -Wno-style --top-module $d --Mdir "$md" -CFLAGS -march=native "$@"
    python3 -B "$AUTO/tools/nbagate.py" "$md" | tee "$md.gate"
    if grep -q skipped "$md.gate"; then exit 1; fi
    make -s -C "$md" -f V$d.mk -j "${COMPUTEQ_NCPUS:-1}" OPT_FAST=-O2 OPT_GLOBAL=-O2 OPT_SLOW=-O0 V${d}__ALL.a verilated.o verilated_threads.o
  fi
  probe $d "$md" ${d}_gated
}
V=$AUTO/build/verilator; R=$AUTO/build/rtlmeter
probe piton4 "$V/piton4_t1_v5055" piton4
probe ot_eg "$V/ot_eg_vm_t1" ot_eg
for d in c910 c906 eh1 rocket_s4; do probe $d "$V/${d}_t1_v5055" $d; done
gated piton4 "$R/piton4/piton4.v" "$R/piton4/piton4_core.v"
gated ot_eg "$AUTO/build/ot/ot_eg.v" "$AUTO/build/ot/ot_core.v"
