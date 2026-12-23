#!/bin/sh
# Builds the prototype for the splits used in docs/OPTIMISM.md: build.sh [x4ap] [x4cp] [x4b] [rocket]
# Needs HDLPDES_VERILATOR (5.050 or later) and the designs (README, "OpenTitan Earl Grey"). Earl Grey's analysis takes 15-40 min.
set -e
cd "$(dirname "$0")/../.."
export HDLPDES_NBAGATE=1
o=build/experiments/time_warp; e=experiments/time_warp
[ $# -gt 0 ] || set -- x4ap x4cp x4b rocket
for s; do
  case $s in
    x4cp) design=ot_eg; spec=designs/specs/ot_eg_x4cp.json ;;
    x4*) design=ot_eg; spec=$e/specs/ot_eg_$s.json ;;
    rocket) design=rocket_s4; spec=$e/specs/rocket_2m.json ;;
    *) echo "unknown split $s"; exit 2 ;;
  esac
  mkdir -p $o/$s
  [ -f $o/$s.pkl ] || python3 $e/analyse.py $design inst:$spec $o/$s.pkl
  python3 $e/twgen.py $o/$s.pkl $o/$s
done
