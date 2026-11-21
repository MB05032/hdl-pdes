#!/usr/bin/env bash
# Elaborate an RTL design to a flat *word-level* netlist (yosys JSON): yosys's
# coarse-grain RTLIL cells ($add, $mux, $pmux, $dff, $mem_v2, ...) with no gate
# mapping. Asynchronous resets and enable/sync-reset flops are lowered to plain
# $dff + muxes, and memories are kept as $mem_v2 with asynchronous read ports.
# usage: tools/synth_word.sh <top> <out.json> <file.v>...
set -euo pipefail
top=$1; out=$2; shift 2
ys=$(mktemp --suffix=.ys)
trap 'rm -f "$ys"' EXIT
{
  for f in "$@"; do echo "read_verilog -sv $f"; done
  cat <<YS
hierarchy -check -top $top
proc
flatten
opt_expr
opt_clean
async2sync
opt -nodffe -nosdff
memory -nomap -nordff
opt -nodffe -nosdff
wreduce
opt_clean -purge
dffunmap
stat -width
write_json $out
YS
} > "$ys"
yosys -q -l "${out%.json}.yosys.log" -s "$ys"
