#!/bin/bash
# Runs the probes that build.sh made: run.sh OUT states|share|time [DATA]
#   states  saves a state of every design and program past its start, checks that the probes evaluate like Verilator (one core, 5 min)
#   share   what changes per cycle, and what is used -> DATA/share.jsonl (one core, 2 min)
#   time    saving and restoring, load by cycle, fork -> DATA/{time,vary,fork}.jsonl (4 min, computeq run --exclusive --mem 9G)
# IMAGES: output of ../many_machines/run.sh, the programs for piton4. WL: Earl Grey's workloads, *.scr.39.vmem of tools/ot_workload.py
set -e
me=$(realpath "$0"); data=$(realpath -m "${3:-$(dirname "$me")/data}")
cd "$1"; mkdir -p "$data"
P="matmul sort copy spmv chase48 chase192 shared cached"
rec() { r=$1; f=$2; shift 2; "$@" | sed "s/^{/{\"run\": \"$r\", /" >> "$data/$f.jsonl"; }
of() { case $1 in rocket*) echo rocket_s4;; ot_eg*) echo ot_eg;; *) echo ${1%%_*};; esac; }        # the design of a run
case $2 in
states)
  export FILE_FROM=rom.scr.39.vmem FILE_TO=$WL/base.scr.39.vmem
  for d in piton4 ot_eg c910 c906 eh1 rocket_s4 piton4_gated ot_eg_gated; do ./$d check 6000; done
  for g in "" _gated; do
    ./piton4$g save 60000 piton4$g.st
    for p in $P; do IMAGE=$IMAGES/$p.bin ./piton4$g save 60000 piton4_$p$g.st; done
    for w in base crypto; do FILE_TO=$WL/$w.scr.39.vmem ./ot_eg$g save 200000 ot_eg_$w$g.st; done
  done
  ./c910 save 40000 c910.st; ./c906 save 60000 c906.st; ./eh1 save 50000 eh1.st; ./rocket_s4 save 100000 rocket_s4.st;;
share)
  : > "$data/share.jsonl"
  for s in piton4 $(printf "piton4_%s " $P) rocket_s4 eh1 c906 c910 ot_eg_base ot_eg_crypto; do rec $s share ./$(of $s) share $s.st 8192; done
  export GATE=4
  for s in piton4 piton4_matmul piton4_chase192 ot_eg_base ot_eg_crypto; do rec ${s}_gated share ./$(of $s)_gated share ${s}_gated.st 8192; done;;
time)
  : > "$data/time.jsonl"; : > "$data/vary.jsonl"; : > "$data/fork.jsonl"
  rec bw time ./piton4 bw 4; rec bw time ./piton4 bw 1
  rec piton4 time ./piton4 time piton4.st 4 1,8,32,128 1 5
  rec c910 time ./c910 time c910.st 4 1,8,48 1 5
  rec ot_eg_base time ./ot_eg time ot_eg_base.st 4 1,8,32,96 1 5
  rec piton4_shared_code time ./piton4 time piton4.st 4 1,8,32,128 0 5
  export GATE=4
  rec piton4_gated time ./piton4_gated time piton4_gated.st 4 1,8,32,64 1 5
  rec piton4_chase192_gated time ./piton4_gated time piton4_chase192_gated.st 4 64 1 5
  rec ot_eg_base_gated time ./ot_eg_gated time ot_eg_base_gated.st 4 1,8,32,64 1 5
  NO_IMAGE=1 rec piton4_large time ./piton4 time piton4.st 4 273 1 3
  for s in piton4 piton4_matmul piton4_chase192 ot_eg_base ot_eg_crypto c910; do rec $s vary ./$(of $s) vary $s.st 4000 5; done
  for s in piton4 piton4_matmul piton4_sort piton4_spmv piton4_chase192 piton4_cached ot_eg_base ot_eg_crypto; do
    rec ${s}_gated vary ./$(of $s)_gated vary ${s}_gated.st 4000 5; done
  for a in "1 1 40" "4 1 40" "4 4 40" "4 1 15"; do rec fork fork ./fork $a 5; done;;
*) sed -n '2,7s/^# //p' "$me"; exit 2;;
esac
