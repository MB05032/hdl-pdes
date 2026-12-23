#!/usr/bin/env python3
"""OpenTitan Earl Grey benchmark (design `ot_eg`): sources, boot images and plain Verilog.

Steps (each skipped when its output is up to date):
 1. Clone lowRISC/opentitan at a pinned release into designs/third_party/opentitan/src and a
    Python venv with fusesoc; `fusesoc --setup` of chip_earlgrey_verilator gives the file list
    and a self-contained copy of the sources (designs/third_party/opentitan/build/src).
 2. Boot images: the ROM program designs/ot/sw (our own workload, not OpenTitan's ROM) is
    scrambled for rom_ctrl; the OTP image puts life cycle in RMA, so the ROM integrity check
    is skipped and the CPU is enabled.
 3. build/ot/ot_eg.v: the benchmark top (ANSI ports for tools/verilator_ref.py) around
    ot_core, which is OpenTitan's Verilator chip top with the two images as parameters.
    SPI device and USB pads are tied idle; UART and 7 GPIOs are pads.
 4. sv2v (SYNTHESIS defined) to build/ot/ot_core.v, then small fix-ups so yosys reads it.
    The monolithic reference and the split are both built from this file.

usage: tools/gen_ot.py [--force]
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OT = os.path.join(ROOT, "designs", "third_party", "opentitan")
SRC = os.path.join(OT, "src")
FS = os.path.join(OT, "build")             # fusesoc build root
FSRC = os.path.join(FS, "src")
VENV = os.path.join(OT, "venv")
SW = os.path.join(ROOT, "designs", "ot", "sw")
OUT = os.path.join(ROOT, "build", "ot")
TAG = "Earlgrey-PROD-M6"
SV2V_VER = "v0.0.13"
LC_SEED = "40182201019264397688411770949626922549663256047001778394918990008320537410392"
OTP_SEED = "36021179872380457113239299468132194022238108125576166239904535336103582949069"
CORE = "lowrisc:systems:chip_earlgrey_verilator"
VC = os.path.join(FS, "lint-verilator", "lowrisc_systems_chip_earlgrey_verilator_0.1.vc")


def sh(cmd, **kw):
    print("+", cmd if isinstance(cmd, str) else " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, shell=isinstance(cmd, str), **kw)


def stale(out, deps):
    return not os.path.exists(out) or any(os.path.getmtime(d) > os.path.getmtime(out) for d in deps)


def fetch():
    if not os.path.isdir(SRC):
        sh(["git", "clone", "-q", "--depth", "1", "--branch", TAG,
            "https://github.com/lowRISC/opentitan.git", SRC])
    py = os.path.join(VENV, "bin", "python")
    if not os.path.exists(os.path.join(VENV, "bin", "fusesoc")):
        sh([sys.executable, "-m", "venv", VENV])
        sh([os.path.join(VENV, "bin", "pip"), "install", "-q",
            "https://github.com/lowRISC/fusesoc/archive/refs/tags/ot-0.5.dev0.zip",
            "https://github.com/lowRISC/edalize/archive/refs/tags/v0.4.0.zip",
            "hjson", "mako", "pyyaml", "pycryptodome", "tabulate", "semantic_version", "jinja2",
            "libcst", "pyelftools"])
    if not os.path.exists(VC):
        env = dict(os.environ, PATH=os.path.join(VENV, "bin") + ":" + os.environ["PATH"])
        sh([os.path.join(VENV, "bin", "fusesoc"), "--cores-root=" + SRC, "run", "--flag=fileset_top",
            "--target=lint", "--setup", "--build-root=" + FS, CORE], env=env, stdout=subprocess.DEVNULL)
    return py, fetch_sv2v()


def fetch_sv2v():
    sv2v = os.path.join(OT, "tools", "sv2v-Linux", "sv2v")
    if not os.path.exists(sv2v):
        d = os.path.join(OT, "tools")
        os.makedirs(d, exist_ok=True)
        sh(["gh", "release", "download", SV2V_VER, "-R", "zachjs/sv2v", "--pattern", "sv2v-Linux.zip",
            "--clobber", "-D", d])
        zipfile.ZipFile(os.path.join(d, "sv2v-Linux.zip")).extractall(d)
        os.chmod(sv2v, 0o755)
    return sv2v


# sv2v-only workarounds in the fusesoc copy of the sources; behaviour-neutral, idempotent
PATCHES = [
    # sv2v can't part-select an `int unsigned` parameter
    ("lowrisc_ip_spi_device_pkg_0.1/rtl/spi_device_pkg.sv",
     r"(\w+ByteOffset)\[\$clog2\(SramDw / 8\) \+: SramAw\]", r"(\1 >> $clog2(SramDw / 8))"),
    # unused stub branch names a field that no longer exists
    ("lowrisc_ip_entropy_src_0.1/rtl/entropy_src.sv",
     r"\n\s*stub_hw2reg\.debug_status\.main_sm_state\.d = [^;]*;", ""),
    # simulation-only plusarg / display in the memory loader (yosys can't elaborate them)
    ("lowrisc_prim_util_memload_0/rtl/prim_util_memload.svh", r"\n[^\n]*show_mem_paths[^\n]*", ""),
    ("lowrisc_prim_util_memload_0/rtl/prim_util_memload.svh", r"\n[^\n]*Initializing memory %m[^\n]*", ""),
]

# Benchmark configuration: functional mode, no DFT or clock bypass. These change the design
# (both the reference and the split simulate the changed design). A clock mux whose select
# is a flop (scan mode, external-clock bypass, divider step-down) makes every clock below
# it change at two Verilator iteration levels depending on the select's value at run time,
# which a conservative schedule can't place; the workload never uses those modes.
CONFIG = [
    # every prim_clock_mux2 passes its functional input (clk0: sel is 0 outside scan mode,
    # bypass and step-down; also the USB transmit override, unused here)
    ("lowrisc_prim_generic_clock_mux2_0/rtl/prim_generic_clock_mux2.sv",
     r"assign clk_o = \(sel_i & clk1_i\) \| \(~sel_i & clk0_i\);",
     "assign clk_o = clk0_i;  // hdl-pdes benchmark configuration: functional input only"),
    # AST (Verilator bypass build): the io clock's sim-only divide-by-2 for a 96 MHz external
    # clock is stepped down (bypassed) in normal operation: the io clock is the source clock
    ("lowrisc_systems_ast_0.1/rtl/ast_clks_byp.sv",
     r"prim_clock_div #\(\s*\.Divisor\( 2 \)\s*\) u_no_scan_clk_src_io_d1ord2 \(.*?\);",
     "assign clk_src_io_o = clk_src_io;  // hdl-pdes benchmark configuration"),
]


def patch():
    for f, pat, rep in PATCHES + CONFIG:
        p = os.path.join(FSRC, f)
        s = open(p).read()
        t = re.sub(pat, rep, s, flags=re.S)
        if t != s:
            open(p, "w").write(t)
        elif not re.search(re.escape(rep.split("  //")[0]) if "//" in rep else "$^", s) and (f, pat, rep) in CONFIG:
            sys.exit(f"configuration patch did not apply: {f}")


def images(py):
    os.makedirs(OUT, exist_ok=True)
    sh(["make", "-s", "-C", SW])
    rom = os.path.join(OUT, "rom.scr.39.vmem")
    elf = os.path.join(SW, "rom.elf")
    if stale(rom, [elf]):
        env = dict(os.environ, PYTHONPATH=f"{SRC}:{SRC}/hw/ip/rom_ctrl/util")
        sh([py, f"{SRC}/hw/ip/rom_ctrl/util/scramble_image.py",
            f"{SRC}/hw/top_earlgrey/data/autogen/top_earlgrey.gen.hjson", elf, rom], env=env)
    otp = os.path.join(OUT, "otp_rma.vmem")
    if not os.path.exists(otp):
        d = f"{SRC}/hw/ip/otp_ctrl/data"
        sh([py, f"{SRC}/util/design/gen-otp-img.py", "-q",
            "--lc-state-def", f"{SRC}/hw/ip/lc_ctrl/data/lc_ctrl_state.hjson",
            "--mmap-def", f"{d}/otp_ctrl_mmap.hjson", "--img-cfg", f"{d}/otp_ctrl_img_rma.hjson",
            "--add-cfg", f"{d}/otp_ctrl_img_hw_cfg.hjson", "--img-seed", "0",
            "--lc-seed", LC_SEED, "--otp-seed", OTP_SEED, "-o", otp])
    return rom, otp


TOP = """// Generated by tools/gen_ot.py: Earl Grey benchmark top around ot_core (OpenTitan's
// chip top for Verilator, with our boot images). SPI device and USB pads tied idle.
module ot_eg (
  input clk_i,
  input rst_ni,
  input uart_rx,
  input [6:0] gpio_in,
  output uart_tx,
  output [6:0] gpio_out,
  output [6:0] gpio_oe
);
  wire [31:0] d2p, en;
  ot_core #(.RomInit("{rom}"), .OtpInit("{otp}")) u_core (
    .clk_i(clk_i), .rst_ni(rst_ni),
    .cio_gpio_p2d_i({{25'b0, gpio_in}}), .cio_gpio_d2p_o(d2p), .cio_gpio_en_d2p_o(en),
    .cio_gpio_pull_en_o(), .cio_gpio_pull_select_o(),
    .cio_uart_rx_p2d_i(uart_rx), .cio_uart_tx_d2p_o(uart_tx), .cio_uart_tx_en_d2p_o(),
    .cio_spi_device_sck_p2d_i(1'b0), .cio_spi_device_csb_p2d_i(1'b1), .cio_spi_device_sdi_p2d_i(1'b0),
    .cio_spi_device_sdo_d2p_o(), .cio_spi_device_sdo_en_d2p_o(),
    .cio_usbdev_sense_p2d_i(1'b0), .cio_usbdev_dp_pullup_d2p_o(), .cio_usbdev_dn_pullup_d2p_o(),
    .cio_usbdev_dp_p2d_i(1'b1), .cio_usbdev_dp_d2p_o(), .cio_usbdev_dp_en_d2p_o(),
    .cio_usbdev_dn_p2d_i(1'b0), .cio_usbdev_dn_d2p_o(), .cio_usbdev_dn_en_d2p_o(),
    .cio_usbdev_d_p2d_i(1'b1), .cio_usbdev_d_d2p_o(), .cio_usbdev_d_en_d2p_o(),
    .cio_usbdev_se0_d2p_o(), .cio_usbdev_rx_enable_d2p_o(), .cio_usbdev_tx_use_d_se0_d2p_o()
  );
  assign gpio_out = d2p[6:0];
  assign gpio_oe = en[6:0];
endmodule
"""


def postproc(s):
    """Fix-ups of sv2v output so yosys reads it (behaviour-neutral)."""
    # unpacked-array port tied with '{default: 0}: the port is flattened, plain 0 works
    s = re.sub(r"'\{\s*default:\s*1'b0\s*\}", "0", s)
    # yosys can't call functions in port ranges: drop the (width-only) cast there
    s = re.sub(r"^(\s*(?:input|output|inout)\b[^;]*?)sv2v_cast_32\(", r"\1(", s, flags=re.M)
    # spi_device_pkg cmd_info enum members sv2v leaves undeclared (NumCmdInfo = 24)
    enum = {"ReserveEnd": 23, "En4B": 24, "Ex4B": 25, "WrEn": 26}
    s = re.sub(r"\b(?:\w+\.)?spi_device_pkg_CmdInfo(ReserveEnd|En4B|Ex4B|WrEn)\b",
               lambda m: str(enum[m.group(1)]), s)
    # Verilator can't call a function declared in a generate block in a constant: a
    # localparam set through a cast of its own width is set directly instead
    fr = {}
    for m in re.finditer(r"function automatic (?:signed )?\[([^\]]*)\] (sv2v_cast_\w+);", s):
        fr.setdefault(m.group(2), set()).add(m.group(1))
    def whole(a):     # the cast's argument is all of the rest: its parentheses balance
        d = 0
        for ch in a:
            d += (ch == "(") - (ch == ")")
            if d < 0:
                return False
        return d == 0
    s = re.sub(r"^(\s*localparam (?:signed )?\[([^\]]*)\] \w+ = )(sv2v_cast_\w+)\((.*)\);$",
               lambda m: f"{m.group(1)}{m.group(4)};"
               if fr.get(m.group(3)) == {m.group(2)} and whole(m.group(4)) else m.group(0),
               s, flags=re.M)
    # same for prim_util_pkg::vbits copied into a generate block: inline it
    s = re.sub(r"\b\w+_prim_util_pkg_vbits\(([^()]*)\)", r"((\1) == 1 ? 1 : $clog2(\1))", s)
    # streaming operator: the remainder slice sits under `if (rem > 0)` but Verilator rejects
    # its zero width when there is no remainder; make the (dead) width at least 1
    s = re.sub(r"(_sv2v_strm_\w+)_out\[0\+:([^\]]*)\] = \1_inp\[\1_idx\+:\2\];",
               r"\1_out[0+:((\2) > 0 ? (\2) : 1)] = \1_inp[\1_idx+:((\2) > 0 ? (\2) : 1)];", s)
    return s


def convert(sv2v, rom, otp, force):
    top = os.path.join(OUT, "ot_eg.v")
    t = TOP.format(rom=rom, otp=otp)
    if not os.path.exists(top) or open(top).read() != t:
        open(top, "w").write(t)
    core_sv = os.path.join(OUT, "ot_core.sv")
    s = open(os.path.join(FSRC, "lowrisc_systems_chip_earlgrey_verilator_0.1/rtl/chip_earlgrey_verilator.sv")).read()
    s = s.replace("module chip_earlgrey_verilator (",
                  'module ot_core #(parameter RomInit = "", parameter OtpInit = "") (')
    s = s.replace("  top_earlgrey #(\n", "  top_earlgrey #(\n    .RomCtrlBootRomInitFile(RomInit),\n"
                  "    .OtpCtrlMemInitFile(OtpInit),\n", 1)
    s = s.replace("endmodule : chip_earlgrey_verilator", "endmodule : ot_core")
    if not os.path.exists(core_sv) or open(core_sv).read() != s:
        open(core_sv, "w").write(s)
    args, files = [], []
    for ln in open(VC):
        ln = ln.strip()
        if ln.startswith("+incdir+"):
            args.append("-I" + os.path.normpath(os.path.join(os.path.dirname(VC), ln[8:])))
        elif ln.startswith("-D"):
            args.append(ln)
        elif re.search(r"\.s?v$", ln) and "chip_earlgrey_verilator.sv" not in ln:
            files.append(os.path.normpath(os.path.join(os.path.dirname(VC), ln)))
    args.append("-DSYNTHESIS")
    out = os.path.join(OUT, "ot_core.v")
    if force or stale(out, [top, core_sv, os.path.abspath(__file__)] + files):
        tmp = out[:-2] + ".tmp.v"
        sh([sv2v] + args + files + [core_sv, top, "--top=ot_eg", "-w", tmp])
        s = open(tmp).read()
        s = re.sub(r"\nmodule ot_eg \(.*?\nendmodule\b", "\n", s, flags=re.S)  # top kept as written
        open(out, "w").write(postproc(s))
        os.remove(tmp)
    return top, out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    py, sv2v = fetch()
    patch()
    rom, otp = images(py)
    top, core = convert(sv2v, rom, otp, a.force)
    print(f"ot_eg: {top} {core} ({os.path.getsize(core) / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
