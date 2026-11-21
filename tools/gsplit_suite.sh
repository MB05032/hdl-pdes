#!/usr/bin/env bash
# Generic compiled-partition suite (tools/gsplit.py): every design x partition is first
# cross-checked against monolithic Verilator, then benchmarked on 1, 2 and 4 threads.
# Partitions come from tools/partan.py (see docs/ROADMAP.md, "Progress").
# usage: tools/gsplit_suite.sh [out.jsonl]   (default results/split/gsplit.jsonl)
set -uo pipefail
cd "$(dirname "$0")/.."
OUT=${1:-results/split/gsplit.jsonl}
P=build/gsplit/parts
mkdir -p "$(dirname "$OUT")" $P

part() {   # design k algos...
  local d=$1 k=$2; shift 2
  [ -f $P/$d.json ] || build/hdlpdes graph designs/netlists/${d}_rtl.net --out $P/$d.json --profile-cycles 1000 >/dev/null
  python3 tools/partan.py $P/$d.json --k "$k" --netlist designs/netlists/${d}_rtl.net --algos "$(IFS=,; echo "$*")" \
    --out $P/$d >/dev/null
}
run() {    # design partition-file [extra args]
  local d=$1 f=$2; shift 2
  if python3 tools/gsplit.py xcheck "$d" "$f" 1000 --threads 1,4 "$@" > /tmp/gsplit_x.$$ 2>&1 &&
     ! grep -q mismatch /tmp/gsplit_x.$$; then
    python3 tools/gsplit.py bench "$d" "$f" --threads 1,2,4 --out "$OUT" "$@" | grep "cycles/s"
  else
    echo "SKIP $d $(basename "$f"): $(grep -E 'COMB|mismatch|failed|internal error|rror' /tmp/gsplit_x.$$ | head -1)"
    echo "{\"design\": \"$d\", \"partition\": \"$(basename "$f" .part)\", \"kind\": \"rejected\"}" >> "$OUT"
  fi
  rm -f /tmp/gsplit_x.$$
}

UNEVEN=clk=4,clk_d1=5,clk_d2=6,clk_d3=7,clk_link=1
part mdsoc_4x2 4 hier:1 domain hdl:multilevel metis
part mdsoc_4u 4 hier:1 domain hdl:multilevel
part mdsoc_2x2 4 hier domain hdl:multilevel
part picorv32_mc4 4 hier metis hdl:multilevel
part crc_bank 4 hier metis
part systolic16 4 'band:row\[(\d+)\]' metis hdl:multilevel

for f in hier_1 domain hdl_multilevel metis; do run mdsoc_4x2 $P/mdsoc_4x2/$f.part; done
for f in hier_1 domain; do run mdsoc_4x2 $P/mdsoc_4x2/$f.part --clock-ratio $UNEVEN; done
for f in dies hier_1 domain hdl_multilevel; do [ -f $P/mdsoc_4u/$f.part ] && run mdsoc_4u $P/mdsoc_4u/$f.part; done
for f in hier domain hdl_multilevel; do run mdsoc_2x2 $P/mdsoc_2x2/$f.part; done
for f in hier metis hdl_multilevel; do run picorv32_mc4 $P/picorv32_mc4/$f.part; done
for f in hier metis; do run crc_bank $P/crc_bank/$f.part; done
for f in 'band_row____d+___' metis hdl_multilevel; do run systolic16 "$P/systolic16/$f.part"; done
