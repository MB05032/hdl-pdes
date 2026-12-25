#!/bin/bash
# Compiles the programs and the probe and logs the traffic: run.sh OUT [PROGRAM ...] (under computeq; 25 s per program)
# PITON: directory of piton4's Verilator model (build/verilator/piton4_t1*, from branch autosplit: tools/gen_rtlmeter.py piton4, then
# tools/vrun.py). VERILATOR_ROOT: of the Verilator that made it. HEX: the design's program.hex, only for dhry.
set -e
cd "$(dirname "$0")"
out=$(realpath -m "$1"); shift
mkdir -p "$out"
[ $# -gt 0 ] || set -- cached dhry matmul sort copy spmv chase48 chase192 shared
if [ ! -x "$out/probe" ]; then
  python3 -B gen_probe.py "$out/probe.cpp"
  g++ -O1 -std=gnu++20 -march=native -I"$PITON" -I"$VERILATOR_ROOT/include" -I"$VERILATOR_ROOT/include/vltstd" "$out/probe.cpp" \
    "$PITON/Vpiton4__ALL.a" "$PITON/verilated.o" "$PITON/verilated_threads.o" -o "$out/probe" -lpthread -latomic
fi
for p in "$@"; do
  if [ "$p" = dhry ]; then
    python3 -B image.py "$HEX" hex "$out/$p.bin"
  else
    d=${p%%[0-9]*}
    riscv64-unknown-elf-gcc -march=rv64gc -mabi=lp64d -mcmodel=medany -O2 -fno-tree-loop-distribute-patterns -ffreestanding -nostdlib -static \
      -T link.ld -D"${d^^}" start.S programs.c -o "$out/$p.elf"
    riscv64-unknown-elf-objcopy -O binary "$out/$p.elf" "$out/$p.raw"
    python3 -B image.py "$out/$p.raw" "$p" "$out/$p.bin"
  fi
  "$out/probe" "$out/$p.bin" 60000 100000 "$out/$p.ev"
done
