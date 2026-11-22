#!/usr/bin/env bash
# Fetch pre-generated Rocket Chip Verilog (LiteX configurations) from
# https://github.com/litex-hub/pythondata-cpu-rocket at a pinned commit.
# Rocket Chip is Apache-2.0 / BSD-3 (see LICENSE after fetching).
# usage: designs/third_party/rocket/fetch.sh [config ...]   (default: small_4_1)
set -euo pipefail
cd "$(dirname "$0")"
REV=d641037640637471e82646e69a055475cd2abfab
URL=https://raw.githubusercontent.com/litex-hub/pythondata-cpu-rocket/$REV/pythondata_cpu_rocket/verilog
get() { [ -s "$2" ] || { curl -sSfL "$URL/$1" -o "$2.tmp" && mv "$2.tmp" "$2"; }; }
curl -sSfL "https://raw.githubusercontent.com/litex-hub/pythondata-cpu-rocket/$REV/LICENSE" -o LICENSE
get vsrc/plusarg_reader.v plusarg_reader.v
for c in "${@:-small_4_1}"; do
  get generated-src/freechips.rocketchip.system.LitexConfig_$c.v LitexConfig_$c.v
  get generated-src/freechips.rocketchip.system.LitexConfig_$c.behav_srams.v LitexConfig_$c.behav_srams.v
done
ls -la
