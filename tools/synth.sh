#!/usr/bin/env bash
# Synthesize an RTL design to a flat gate-level netlist (yosys JSON).
# usage: tools/synth.sh <top> <out.json> <file.v>...
set -euo pipefail
top=$1; out=$2; shift 2
ys=$(mktemp --suffix=.ys)
trap 'rm -f "$ys"' EXIT
{
  for f in "$@"; do echo "read_verilog -sv $f"; done
  cat <<YS
hierarchy -check -top $top
synth -flatten -top $top
async2sync
dfflegalize -cell \$_DFF_P_ 01 -cell \$_DFF_N_ 01
techmap
opt -fast -nodffe -nosdff
abc -g AND,NAND,OR,NOR,XOR,XNOR,ANDNOT,ORNOT,MUX
opt_clean -purge
stat
write_json $out
YS
} > "$ys"
yosys -q -l "${out%.json}.yosys.log" -s "$ys"
