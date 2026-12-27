# Third-party benchmark designs

| Design | Source | License |
|---|---|---|
| `picorv32/picorv32.v` | https://github.com/YosysHQ/picorv32 (main) | ISC (see header of picorv32.v) |
| `iscas89/*.bench` | ISCAS'89 sequential benchmarks, via https://github.com/ispras/hdl-benchmarks | Freely redistributed academic benchmarks (Brglez, Bryan, Kozminski, ISCAS 1989) |

| `rocket/LitexConfig_*.v`, `rocket/plusarg_reader.v` (not tracked; `rocket/fetch.sh` downloads them) | Pre-generated Rocket Chip Verilog from https://github.com/litex-hub/pythondata-cpu-rocket (pinned commit) | Apache-2.0 / BSD-3 (Rocket Chip; `rocket/LICENSE` after fetching) |

These files are unmodified copies.

| `opentitan/` (not tracked; `tools/gen_ot.py` clones it, sets up a venv with fusesoc and downloads sv2v) | OpenTitan Earl Grey RTL from https://github.com/lowRISC/opentitan at tag `Earlgrey-PROD-M6`; the benchmark top, boot images and plain-Verilog conversion are generated under `build/ot/` | Apache-2.0 |
| `rtlmeter/` (not tracked; `tools/gen_rtlmeter.py` clones it) | XuanTie C910, C906 and E906, OpenPiton, VeeR EH1, Vortex and BlackParrot RTL from RTLMeter, https://github.com/verilator/rtlmeter (pinned commit), which takes them from https://github.com/XUANTIE-RV/openc910, https://github.com/XUANTIE-RV/openc906, https://github.com/XUANTIE-RV/opene906, https://github.com/PrincetonUniversity/openpiton, https://github.com/pulp-platform/ariane, https://github.com/chipsalliance/Cores-VeeR-EH1, https://github.com/vortexgpgpu/vortex, https://github.com/pulp-platform/fpnew, https://github.com/black-parrot/black-parrot, https://github.com/bespoke-silicon-group/basejump_stl and https://github.com/bsg-external/HardFloat; the top modules and the plain Verilog are generated under `build/rtlmeter/` | Apache-2.0 (RTLMeter, C910, C906, E906, VeeR EH1, Vortex); OpenPiton: BSD-3 and, for what comes from OpenSPARC T1, GPL-2; BlackParrot, HardFloat: BSD-3; Ariane, fpnew, BaseJump STL: Solderpad 0.51 |
