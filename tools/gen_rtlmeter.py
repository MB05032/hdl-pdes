#!/usr/bin/env python3
"""Benchmark designs from RTLMeter (github.com/verilator/rtlmeter), Verilator's own benchmark suite.

They are held out: nobody made a split for them. tools/autosplit.py partitions them like any other design;
designs/defs/NAME.json describes them to the other tools. The gaps that they showed were closed for every design, and
the constants of the function grouping were picked by timing seven designs, three of these among them. The E906 and
BlackParrot came last: the tools were finished before either was first tried.

  c910   XuanTie C910: two 12-stage out-of-order RV64GC cores with their L2 cache, interrupt controllers,
         AXI interconnect and peripherals. One core runs CoreMark from a memory model in Verilog, the
         other one stays idle. RTLMeter's test bench (not synthesizable) is replaced by the top module
         written here: the same reset, the program as initial memory contents, and as outputs a signature
         of the retired instructions and of the bus traffic, and the console.
  c906   XuanTie C906: one 5-stage in-order RV64GCV core with its caches, interrupt controller, AXI
         interconnect and peripherals, running CoreMark; made the same way.
  piton4 OpenPiton: a mesh of 2 x 2 tiles, each with an Ariane (CVA6) RV64GC core, private caches, a slice
         of the shared L2 cache and routers of three networks, connected through asynchronous FIFOs to
         a chipset with memory, console, boot ROM and interrupt controllers in a second clock domain. All
         four cores run Dhrystone. RTLMeter's memory model in C++ becomes one in Verilog, its boot sequence
         a counter, its console and the program counters of the cores outputs (as signatures); sv2v turns
         the SystemVerilog into Verilog. The original clocks are 1000 and 800 MHz: --clock-ratio clk=4,clk_io=5.
  eh1    VeeR EH1: a dual-issue in-order RV32IMC core with instruction cache, closely coupled memories, interrupt
         controller and AXI ports, running CoreMark from memories that answer in the next cycle. RTLMeter's
         default configuration: registers keep their values by an enable.
  eh1_asic   the same core with a clock gate in front of every register group instead (configuration "asic")
  vortex1    Vortex: a GPU core for RISC-V programs with 4 warps of 4 threads, floating-point lanes, caches and local
         memory (RTLMeter's configuration "mini"). It multiplies two matrices (sgemm, 1.4 million cycles). RTLMeter's
         memory model in C++ becomes one in Verilog with the same timing, its loading of the start registers a counter.
  vortex4    the same with four cores, which share the caches
  e906   XuanTie E906: a small in-order RV32 core with floating-point unit, caches, interrupt controller, AHB interconnect and
         peripherals, running CoreMark from its instruction memory; made like the C906.
  bp4    BlackParrot: 2 x 2 tiles, each with an in-order RV64GC core, coherent caches and a slice of the L2 cache, on
         networks with wormhole routers. The first runs Dhrystone, the others wait. RTLMeter's memory, host and loader become synthesizable
         with the same timing; sv2v takes three minutes and 4 GB for it.

The sources stay third-party files (each with its own licence) under designs/third_party/rtlmeter,
which is not part of this repository. Output: build/rtlmeter/NAME/.

usage: tools/gen_rtlmeter.py NAME [--test T] [--iterations N]
"""
import argparse
import os
import re
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gen_ot  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO = os.path.join(ROOT, "designs", "third_party", "rtlmeter", "repo")
REV = "17db338a932e7760b135dcbd1534d306241e1666"
URL = "https://github.com/verilator/rtlmeter.git"


def fetch(folder):
    """The pinned revision, with only the needed design checked out."""
    d = os.path.join(REPO, "designs", folder)
    if os.path.isdir(d):
        return d
    if not os.path.isdir(REPO):
        os.makedirs(REPO)
        for c in (["init", "-q"], ["remote", "add", "origin", URL], ["sparse-checkout", "set", "designs/" + folder],
                  ["fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", REV], ["checkout", "-q", "FETCH_HEAD"]):
            subprocess.run(["git", "-C", REPO] + c, check=True)
    else:
        subprocess.run(["git", "-C", REPO, "sparse-checkout", "add", "designs/" + folder], check=True)
    return d


def sources(d, key="verilogSourceFiles", conf=None):
    """verilogSourceFiles (or verilogIncludeFiles) of the design's descriptor, in order, then those of a configuration."""
    head, _, confs = open(os.path.join(d, "descriptor.yaml")).read().partition("\nconfigurations:\n")
    out = []
    for t in [head] + ([re.search(rf"\n  {conf}:\n(.*?)(?=\n  \w+:\n|\Z)", "\n" + confs, re.S).group(1)] if conf else []):
        m = re.search(rf"\n *{key}:\n((?: +(?:- |#).*\n)+)", "\n" + t)
        out += [x.strip()[2:] for x in m.group(1).split("\n") if x.strip().startswith("- ")]
    return out


def put(path, text):
    """Write a file unless it has this content already. (Another program needs no rebuild, because it is read at the start of a run. The
    memories of bp4 and Vortex are part of the top module: there the program is built into a split, and the tools elaborate again.)"""
    if not os.path.exists(path) or open(path).read() != text:
        open(path, "w").write(text)


def sub(t, pat, rep, what, count=1):
    t, n = re.subn(pat, rep, t, flags=re.S)
    if n != count:
        sys.exit(f"patch did not apply ({n} times instead of {count}): {what}")
    return t


C910_MEM = """
// Memory of 1 MB in 128-bit words, with the program as initial contents. Addresses above 512 KB share the upper
// half (the original has 32 MB, of which the programs use the program area and a stack).
module f_spsram_large(input [20:0] A, input CEN, input CLK, input [127:0] D, output reg [127:0] Q, input [15:0] WEN);
  reg [127:0] mem [0:65535];
  reg [15:0] hold;
  wire [15:0] ia = {|A[20:15], A[14:0]};
  wire [15:0] addr = CEN ? hold : ia;
  initial $readmemh("@HEX@", mem);
  always @(posedge CLK) if (!CEN) hold <= ia;
  integer i;
  always @(posedge CLK)
    for (i = 0; i < 16; i = i + 1)
      if (!CEN && !WEN[i]) begin
        mem[addr][8*i +: 8] <= D[8*i +: 8];
        Q[8*i +: 8] <= D[8*i +: 8];
      end else Q[8*i +: 8] <= mem[addr][8*i +: 8];
endmodule
"""

C910_OBS = ("assign obs_bus = {biu_pad_arvalid, biu_pad_awvalid, biu_pad_wvalid, biu_pad_rready, "
            "biu_pad_wdata[37:0] ^ biu_pad_wdata[101:64], biu_pad_awaddr, biu_pad_araddr};\n"
            "assign obs_wr = {biu_pad_awvalid & pad_biu_awready, biu_pad_awaddr[31:0] == 32'h01fffff0 && biu_pad_awlen == 0, "
            "biu_pad_wvalid & pad_biu_wready, biu_pad_wstrb, biu_pad_wdata[103:96], biu_pad_wdata[71:64], biu_pad_wdata[39:32], biu_pad_wdata[7:0]};\n")

C910_TOP = """// Generated by tools/gen_rtlmeter.py: XuanTie C910 running CoreMark.
module c910(input clk, input rst_b, output [31:0] sig, output [8:0] con, output uart, output [7:0] gpio);
  wire [122:0] retired;
  wire [121:0] bus;
  wire [50:0] wr;
  soc x_soc(.i_pad_clk(clk), .i_pad_rst_b(rst_b), .i_pad_jtg_trst_b(rst_b), .i_pad_jtg_tclk(1'b0), .i_pad_jtg_tdi(1'b0),
            .i_pad_jtg_tms(1'b1), .i_pad_uart0_sin(1'b1), .o_pad_jtg_tdo(), .o_pad_uart0_sout(uart),
            .b_pad_gpio_porta(gpio), .obs_retired(retired), .obs_bus(bus), .obs_wr(wr));
  // signature of the retired instructions and the bus traffic
  reg [122:0] r;
  reg [121:0] b;
  reg [31:0] s;
  always @(posedge clk or negedge rst_b)
    if (!rst_b) begin r <= 0; b <= 0; s <= 0; end
    else begin
      r <= retired;
      b <= bus;
      s <= {s[30:0], s[31] ^ s[21] ^ s[1] ^ s[0]} ^ r[31:0] ^ r[63:32] ^ r[95:64] ^ {5'b0, r[122:96]} ^ b[31:0] ^ b[63:32] ^ b[95:64] ^ {6'b0, b[121:96]};
    end
  assign sig = s;
  // console: single writes to 0x01fffff0; con[8] marks a character
  reg sel, cv;
  reg [7:0] cc;
  wire now = wr[50] ? wr[49] : sel;
  always @(posedge clk or negedge rst_b)
    if (!rst_b) begin sel <= 0; cv <= 0; cc <= 0; end
    else begin
      sel <= now;
      cv <= now && wr[48] && (wr[47:32] == 16'hf || wr[47:32] == 16'hf0 || wr[47:32] == 16'hf00 || wr[47:32] == 16'hf000);
      cc <= wr[32] ? wr[7:0] : wr[36] ? wr[15:8] : wr[40] ? wr[23:16] : wr[31:24];
    end
  assign con = {cv, cc};
endmodule
"""


def program(d, out, a):
    """The program of a test as initial memory contents, 128-bit words. Returns the file."""
    # big-endian 32-bit words; inst.pat at 0, data.pat at 256 KB
    mem = [0] * 65536
    for f, base in (("inst.pat", 0), ("data.pat", 0x4000)):
        w = []
        for ln in open(os.path.join(d, "tests", a.test or "cmark", f)):
            ln = ln.split("//")[0].strip()
            if ln.startswith("@"):
                w += [0] * (int(ln.split()[0][1:], 16) - len(w))
                ln = " ".join(ln.split()[1:])
            w += [int(x, 16) for x in ln.split()]
        if f == "data.pat":
            w[0] = int.from_bytes((a.iterations or 1000).to_bytes(4, "little"), "big")
        b = b"".join(x.to_bytes(4, "big") for x in w)
        if len(b) > 0x40000:
            sys.exit(f"{f}: too large")
        for i in range(0, len(b), 16):
            mem[base + i // 16] = int.from_bytes(b[i:i + 16].ljust(16, b"\0"), "little")
    hx = os.path.join(out, "program.hex")
    put(hx, "\n".join(f"{x:032x}" for x in mem) + "\n")
    return hx


def c906(a):
    d = fetch("XuanTie-C906")
    out = os.path.join(ROOT, "build", "rtlmeter", "c906")
    os.makedirs(out, exist_ok=True)
    hx = program(d, out, a)
    T = []
    for f in sources(d):
        n = os.path.basename(f)
        if n in ("tb.v", "f_spsram_524288x128.v"):
            continue
        t = open(os.path.join(d, f)).read()
        if n in ("gpio.v", "apb.v", "soc.v"):    # GPIO pads: outputs
            t = sub(t, r"\binout\b", "output", n)
            if n == "gpio.v":
                t = sub(t, r"1'bz", "1'b0", n, 8)
        if n == "axi_slave128.v":                # the upper 8 MB: no program in it
            t = sub(t, r"f_spsram_524288x128(\s+x_f_spsram_524288x128_H)", r"f_spsram_upper\1", n)
        if n == "soc.v":
            t = sub(t, r"module soc\(\n", "module soc(\n  obs_retired,\n  obs_bus,\n  obs_wr,\n", n)
            t = sub(t, r"\ninput            i_pad_clk;", "\noutput [122:0] obs_retired;\noutput [121:0] obs_bus;\noutput [50:0] obs_wr;\n"
                    "input            i_pad_clk;", n)
            t = sub(t, r"cpu_sub_system_axi  x_cpu_sub_system_axi \(", "assign obs_retired = {82'b0, biu_pad_retire_0, biu_pad_retire_pc_0};\n"
                    + C910_OBS.replace("01fffff0", "90000000") + "cpu_sub_system_axi  x_cpu_sub_system_axi (", n)
        T.append(f"// ---- {n}\n{t}\n")
    m = C910_MEM.replace("f_spsram_large(input [20:0] A", "f_spsram_524288x128(input [18:0] A").replace("|A[20:15]", "|A[18:15]")
    T.append(m.replace("@HEX@", hx))
    T.append(re.sub(r"  initial .*\n", "", m[m.index("module"):]).replace("f_spsram_524288x128", "f_spsram_upper"))
    put(os.path.join(out, "c906_core.v"), "".join(T))
    put(os.path.join(out, "c906.v"), C910_TOP.replace("C910", "C906").replace("c910", "c906").replace("01fffff0", "90000000")
        .replace(".i_pad_rst_b(rst_b)", ".i_pad_rst_b(rst_b), .i_pad_jtg_nrst_b(rst_b)"))
    print(f"{out}: {sum(t.count(chr(10)) for t in T):,} lines")


def c910(a):
    d = fetch("XuanTie-C910")
    out = os.path.join(ROOT, "build", "rtlmeter", "c910")
    os.makedirs(out, exist_ok=True)
    hx = program(d, out, a)
    T = ["`define APB_BASE_ADDR 40'hb0000000\n"]   # (in the original test bench)
    for f in sources(d):
        n = os.path.basename(f)
        if n in ("tb.v", "f_spsram_large.v"):
            continue
        t = open(os.path.join(d, f)).read()
        if n in ("gpio.v", "apb.v", "soc.v"):    # GPIO pads: outputs
            t = sub(t, r"\binout\b", "output", n)
            if n == "gpio.v":
                t = sub(t, r"1'bz", "1'b0", n, 8)
        if n == "axi2ahb.v":                     # (delays that only keep a waveform readable)
            t = sub(t, r"assign #1 ", "assign ", n, 3)
        if n == "cpu_sub_system_axi.v":
            t = sub(t, r"(module cpu_sub_system_axi.*?\()(.*?\n\s*\);)", r"\1\n  obs_retired,\2" + """
output [122:0] obs_retired;
wire [39:0] obs_pc0, obs_pc1, obs_pc2;
wire obs_v0, obs_v1, obs_v2;
assign obs_retired = {obs_v2, obs_v1, obs_v0, obs_pc2, obs_pc1, obs_pc0};
""", n)
            for i in range(3):
                t = sub(t, r"\.core0_pad_retire%d(\s*)\(\s*\)" % i, r".core0_pad_retire%d\1(obs_v%d)" % (i, i), n)
                t = sub(t, r"\.core0_pad_retire%d_pc(\s*)\(\s*\)" % i, r".core0_pad_retire%d_pc\1(obs_pc%d)" % (i, i), n)
        if n == "soc.v":
            t = sub(t, r"module soc\(\n", "module soc(\n  obs_retired,\n  obs_bus,\n  obs_wr,\n", n)
            t = sub(t, r"\ninput            i_pad_clk;", "\noutput [122:0] obs_retired;\noutput [121:0] obs_bus;\noutput [50:0] obs_wr;\n"
                    "input            i_pad_clk;", n)
            t = sub(t, r"cpu_sub_system_axi  x_cpu_sub_system_axi \(", C910_OBS
                    + "cpu_sub_system_axi  x_cpu_sub_system_axi (\n  .obs_retired (obs_retired),", n)
        T.append(f"// ---- {n}\n{t}\n")
    T.append(C910_MEM.replace("@HEX@", hx))
    put(os.path.join(out, "c910_core.v"), "".join(T))
    put(os.path.join(out, "c910.v"), C910_TOP)
    print(f"{out}: {sum(t.count(chr(10)) for t in T):,} lines")


PITON_MEM = """
// Memory of 1 MB as lines of 64 bytes, with the program as initial contents (in place of the DPI functions)
reg [511:0] mem [0:@LAST@];
initial $readmemh("@HEX@", mem);
wire [@AW@:0] mem_line = msg_addr[6 +: @AW@ + 1];
wire [511:0] mem_rd = mem[mem_line];
wire [63:0] mem_word = mem_rd[64 * msg_addr[5:3] +: 64] & write_mask;
wire mem_st = msg_type == `MSG_TYPE_STORE_MEM, mem_ncst = msg_type == `MSG_TYPE_NC_STORE_REQ;
reg [511:0] mem_mask, mem_wr;
integer k;

always @ *
begin
    mem_mask = 512'b0;
    mem_wr = 512'b0;
    for (k = 0; k < 8; k = k + 1)
        if (mem_st || msg_data_size == `MSG_DATA_SIZE_64B)
        begin
            mem_mask[64 * k +: 64] = {64{1'b1}};
            mem_wr[64 * k +: 64] = buf_in_mem_f[3 + k];
        end
        else if (msg_data_size == `MSG_DATA_SIZE_32B)
        begin
            mem_mask[64 * k +: 64] = {64{k / 4 == msg_addr[5]}};
            mem_wr[64 * k +: 64] = buf_in_mem_f[3 + k % 4];
        end
        else if (msg_data_size == `MSG_DATA_SIZE_16B)
        begin
            mem_mask[64 * k +: 64] = {64{k / 2 == msg_addr[5:4]}};
            mem_wr[64 * k +: 64] = buf_in_mem_f[3 + k % 2];
        end
        else
        begin
            mem_mask[64 * k +: 64] = k == msg_addr[5:3] ? write_mask : 64'b0;
            mem_wr[64 * k +: 64] = buf_in_mem_f[3];
        end
end

always @ (posedge clk)
    if (mem_valid_in && mem_ready_in && (mem_st || mem_ncst))
        mem[mem_line] <= (mem_rd & ~mem_mask) | (mem_wr & mem_mask);

always @ *
begin
    for (k = 0; k < 8; k = k + 1)
        msg_send_data[k] = mem_rd[64 * k +: 64];
    msg_send_type = `MSG_TYPE_ERROR;
    msg_send_length = 8'd0;
    case (msg_type)
    `MSG_TYPE_LOAD_MEM:
    begin
        msg_send_type = `MSG_TYPE_LOAD_MEM_ACK;
        msg_send_length = 8'd8;
    end
    `MSG_TYPE_STORE_MEM:
        msg_send_type = `MSG_TYPE_STORE_MEM_ACK;
    `MSG_TYPE_NC_STORE_REQ:
        msg_send_type = `MSG_TYPE_NC_STORE_MEM_ACK;
    `MSG_TYPE_NC_LOAD_REQ:
    begin
        msg_send_type = `MSG_TYPE_NC_LOAD_MEM_ACK;
        msg_send_length = 8'd1;
        case (msg_data_size)
        `MSG_DATA_SIZE_1B: msg_send_data[0] = {8{mem_word[63 - 8 * msg_addr[2:0] -: 8]}};
        `MSG_DATA_SIZE_2B: msg_send_data[0] = {4{mem_word[63 - 16 * msg_addr[2:1] -: 16]}};
        `MSG_DATA_SIZE_4B: msg_send_data[0] = {2{mem_word[63 - 32 * msg_addr[2] -: 32]}};
        `MSG_DATA_SIZE_8B: msg_send_data[0] = mem_rd[64 * msg_addr[5:3] +: 64];
        `MSG_DATA_SIZE_16B:
        begin
            msg_send_length = 8'd2;
            for (k = 0; k < 2; k = k + 1)
                msg_send_data[k] = mem_rd[128 * msg_addr[5:4] + 64 * k +: 64];
        end
        `MSG_DATA_SIZE_32B:
        begin
            msg_send_length = 8'd4;
            for (k = 0; k < 4; k = k + 1)
                msg_send_data[k] = mem_rd[256 * msg_addr[5] + 64 * k +: 64];
        end
        default: msg_send_length = 8'd8;
        endcase
    end
    endcase
end

"""

PITON_TOP = """// Generated by tools/gen_rtlmeter.py: OpenPiton, a mesh of 2 x 2 tiles with an Ariane core each, running Dhrystone on all four.
module piton4(input clk, input clk_io, input rst_n, output [127:0] sig, output [31:0] sig_bus, output [8:0] con, output [3:0] done);
  // the boot sequence of the original test bench
  reg [8:0] t;
  reg pll_rst_n, clk_en, sys_rst_n;
  wire lock;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin t <= 0; pll_rst_n <= 0; clk_en <= 0; sys_rst_n <= 0; end
    else begin
      if (t < 99 || (lock && t != 9'h1ff)) t <= t + 1;
      pll_rst_n <= t >= 99;
      clk_en <= t >= 109;
      sys_rst_n <= t >= 209;
    end
  wire [259:0] pc;
  wire [73:0] bus;
  system system(.obs_pc(pc), .obs_bus(bus), .obs_con(con), .chip_io_slew(1'b1), .chip_io_impsel(2'b11), .core_ref_clk(clk), .io_clk(clk),
                .chipset_clk(clk_io), .sys_rst_n(sys_rst_n), .pll_rst_n(pll_rst_n), .clk_en(clk_en), .pll_bypass(1'b1), .pll_rangea(5'b00001),
                .pll_lock(lock), .clk_mux_sel(2'b00), .jtag_clk(1'b0), .jtag_rst_l(sys_rst_n), .jtag_modesel(1'b1), .jtag_datain(1'b0),
                .jtag_dataout(), .async_mux(1'b1), .sw(8'b0), .leds());
  genvar i;
  generate
    for (i = 0; i < 4; i = i + 1) begin : g
      pc_sig s(.clk(clk), .rst_n(rst_n), .valid(pc[65 * i + 64]), .pc(pc[65 * i +: 64]), .sig(sig[32 * i +: 32]), .done(done[i]));
    end
  endgenerate
  bus_sig b(.clk(clk), .rst_n(rst_n), .bus(bus), .sig(sig_bus));
endmodule

// signature of the instructions that a core retired; done: it reached the address where the program ends
module pc_sig(input clk, input rst_n, input valid, input [63:0] pc, output reg [31:0] sig, output reg done);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin sig <= 0; done <= 0; end
    else if (valid) begin
      sig <= {sig[30:0], sig[31] ^ sig[21] ^ sig[1] ^ sig[0]} ^ pc[31:0] ^ pc[63:32];
      if (pc == 64'h80000220) done <= 1;
    end
endmodule

// signature of the traffic between chip and chipset
module bus_sig(input clk, input rst_n, input [73:0] bus, output reg [31:0] sig);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) sig <= 0;
    else sig <= {sig[30:0], sig[31] ^ sig[21] ^ sig[1] ^ sig[0]} ^ bus[31:0] ^ bus[63:32] ^ {22'b0, bus[73:64]};
endmodule
"""


def piton4(a):
    d = fetch("OpenPiton")
    out = os.path.join(ROOT, "build", "rtlmeter", "piton4")
    n, lines = 4, 16384                          # cores; memory: 1 MB in lines of 64 bytes
    os.makedirs(os.path.join(out, "src"), exist_ok=True)
    # the test's memory image (64-bit words, first byte on top), with the number of cores and iterations (little-endian)
    b = bytearray(open(os.path.join(d, "tests", a.test or "dhry", "mem.bin"), "rb").read()).ljust(64 * lines, b"\0")
    b[0x680:0x688] = n.to_bytes(8, "little")
    b[0x688:0x690] = (a.iterations or 100000).to_bytes(8, "little")
    hx = os.path.join(out, "program.hex")
    put(hx, "".join(f"{sum(int.from_bytes(b[i + 8 * k:i + 8 * k + 8], 'big') << 64 * k for k in range(8)):0128x}\n"
                    for i in range(0, len(b), 64)))
    mem = PITON_MEM.replace("@LAST@", str(lines - 1)).replace("@AW@", str(lines.bit_length() - 2)).replace("@HEX@", hx)

    def ports(pat, extra, inst="", con="", k=1):
        """A patch: more ports for a module, and their connections in an instance inside it."""
        def fn(t, what):
            t = sub(t, pat, lambda m: m.group(0) + extra, what)
            return sub(t, inst, lambda m: m.group(0) + con, what, k) if inst else t
        return fn

    def memory(t, what):
        t = sub(t, r'import "DPI-C" function void load_memory.*?\nend\n(?=\nreg mem_valid_in;)', "", what)
        return sub(t, r"\nalways @ \*\nbegin\n    // initialize to get rid of msim warnings.*?(?=\nl2_encoder encoder\()", lambda m: mem, what)

    def uart(t, what):
        t = ports(r"module fake_uart \(", "\n    output [8:0] obs_con,")(t, what)
        return sub(t, r"integer file;.*?\nend\n\n?always .*?\nend\n",
                   "assign obs_con = {m_axi_awvalid & m_axi_wvalid & (m_axi_awaddr[2:0] == 3'b0), m_axi_wdata[7:0]};\n", what)

    def impl(t, what):
        t = ports(r"\nmodule chipset_impl\(", "\n    output [8:0] obs_con,", r"fake_uart fake_uart \(", "\n    .obs_con(obs_con),")(t, what)
        t = sub(t, r"\(`PITON_CORE\d+_INST_DONE\)", "(1'b0)", what, n)
        return sub(t, r"\(`PITON_CORE\d+_PC_W\d+\)", "(64'b0)", what, n)

    def system(t, what):
        t = ports(r"\nmodule system\(", f"\n    output [{65 * n - 1}:0] obs_pc,\n    output [73:0] obs_bus,\n    output [8:0] obs_con,",
                  r"\nchipset chipset\(", "\n    .obs_con(obs_con),")(t, what)
        return sub(t, r"\nchip chip\(", "\nassign obs_bus = {intf_chip_data, intf_chip_channel, intf_chip_credit_back, chip_intf_data, chip_intf_channel, "
                   "chip_intf_credit_back};\nchip chip(\n    .obs_pc(obs_pc),", what)

    def chip(t, what):
        t = ports(r"\nmodule chip\(", f"\n   output [{65 * n - 1}:0] obs_pc,")(t, what)
        for i in range(n):
            t = sub(t, rf"\ntile\s+(?:#\([^;]*?\)\s*)?tile{i} \(", lambda m: m.group(0) + f"\n    .obs_pc(obs_pc[{65 * i} +: 65]),", what)
        return t

    def cva6(t, what):
        t = ports(r"\n\) \(\n", "  output logic [64:0] obs_pc,\n")(t, what)
        return sub(t, r"\n`endif // PITON_ARIANE\n", "\n  assign obs_pc = {piton_pc_vld, piton_pc};\n`endif // PITON_ARIANE\n", what)

    patches = {
        "fake_mem_ctrl.v": memory, "fake_uart.v": uart, "chipset_impl.tmp.v": impl, "system.v": system, "chip.tmp.v": chip, "cva6.sv": cva6,
        # (the packets that wake the threads of a SPARC core: none for Ariane)
        "ciop_iob.tmp.v": lambda t, what: sub(t, r"\n\);\n.*endmodule", "\n);\nalways @ *\nbegin\n    noc_out_val = 1'b0;\n"
                                              "    noc_out_data = `NOC_DATA_WIDTH'b0;\nend\nendmodule", what),
        "chipset.v": ports(r"\nmodule chipset\(", "\n    output [8:0] obs_con,", r"\nchipset_impl    chipset_impl    \(", "\n    .obs_con(obs_con),"),
        "tile.tmp.v": ports(r"\nmodule tile\(", "\n    output wire [64:0] obs_pc,", r"ariane_verilog_wrap #\([^;]*?\) core \(", "\n        .obs_pc      ( obs_pc ),"),
        "ariane_verilog_wrap.sv": ports(r"\n\) \(\n", "  output [64:0] obs_pc,\n", r"\n  \) ariane \(\n", "    .obs_pc,\n"),
        "ariane.sv": ports(r"\n\) \(\n", "  output logic [64:0] obs_pc,\n", r"\n  \) i_cva6 \(\n", "    .obs_pc,\n"),
    }
    F, inc = [], os.path.join(out, "inc")
    for f in sources(d, conf="2x2"):
        b = os.path.basename(f)
        if b in ("top.v", "monitor.tmp.v", "pc_cmp.tmp.v", "instr_tracer.sv", "instr_tracer_if.sv", "nc_inv_chk.v"):
            continue                             # (test bench)
        F.append(os.path.join(d, f))
        if b in patches:
            t = patches.pop(b)(open(F[-1]).read(), b)
            F[-1] = os.path.join(out, "src", b)
            put(F[-1], t)
    if patches:
        sys.exit(f"not found: {', '.join(patches)}")
    os.makedirs(inc, exist_ok=True)
    for f in sources(d, "verilogIncludeFiles", "2x2"):
        put(os.path.join(inc, os.path.basename(f)), open(os.path.join(d, f)).read() + "\n")     # (sv2v wants the last line to end)
    core, new = (os.path.join(out, x) for x in ("piton4_core.v", "new.v"))
    subprocess.run([gen_ot.fetch_sv2v(), "-DVERILATOR", "-DDSYNC_MUX", "-DDISABLE_ALL_MONITORS", "-I" + inc] + F
                   + ["--top=system", "-w", new], check=True)
    # (Yosys knows an asynchronous reset by its `if`)
    put(core, sub(open(new).read(), r"(always @\(posedge \w+ or negedge (\w+)\)) (\S[^\n]*) <= \((~\2) \? ([^\n]*) : ([^\n]*)\);",
                  r"\1 if (\4) \3 <= \5; else \3 <= \6;", "registers", 3))
    os.remove(new)
    put(os.path.join(out, "piton4.v"), PITON_TOP)
    print(f"{out}: {open(core).read().count(chr(10)):,} lines")


EH1_TOP = """// Generated by tools/gen_rtlmeter.py: VeeR EH1 running CoreMark.
module @NAME@(input clk, input rst_n, output [31:0] sig, output [8:0] con);
  // as in RTLMeter's test bench, the reset of the debug unit ends after 3 cycles and that of the core after 6
  reg [2:0] cnt;
  always @(negedge clk or negedge rst_n) if (!rst_n) cnt <= 0; else if (cnt != 6) cnt <= cnt + 1;
  wire porst_l = cnt > 2, rst_l = cnt > 5;

  wire i_arvalid, i_rvalid, i_rready;
  wire [2:0] i_arid, i_rid;
  wire [31:0] i_araddr;
  wire [63:0] i_rdata;
  @NAME@_mem #(3) imem(.clk(clk), .rst_l(rst_l), .arvalid(i_arvalid), .araddr(i_araddr), .arid(i_arid), .rvalid(i_rvalid), .rdata(i_rdata), .rid(i_rid),
                       .awvalid(1'b0), .awaddr(32'b0), .awid(3'b0), .wdata(64'b0), .wstrb(8'b0), .bvalid(), .bid());

  wire l_awvalid, l_awready, l_wvalid, l_wready, l_bvalid, l_bready, l_arvalid, l_arready, l_rvalid, l_rready, l_rlast;
  wire [3:0] l_awid, l_bid, l_arid, l_rid;
  wire [31:0] l_awaddr, l_araddr;
  wire [2:0] l_awsize, l_arsize;
  wire [63:0] l_wdata, l_rdata;
  wire [7:0] l_wstrb;
  wire [1:0] l_bresp, l_rresp;
  wire m_awvalid, m_arvalid, m_rvalid, m_bvalid;
  wire [3:0] m_rid, m_bid;
  wire [63:0] m_rdata, d_rdata;
  @NAME@_mem #(4) lmem(.clk(clk), .rst_l(rst_l), .arvalid(m_arvalid), .araddr(l_araddr), .arid(l_arid), .rvalid(m_rvalid), .rdata(m_rdata), .rid(m_rid),
                       .awvalid(m_awvalid), .awaddr(l_awaddr), .awid(l_awid), .wdata(l_wdata), .wstrb(l_wstrb), .bvalid(m_bvalid), .bid(m_bid));

  wire d_awvalid, d_awready, d_wvalid, d_wready, d_bvalid, d_bready, d_arvalid, d_arready, d_rvalid, d_rready, d_rlast;
  wire [1:0] d_bresp, d_rresp;
  axi_lsu_dma_bridge #(4, 4) bridge(.clk(clk), .reset_l(rst_l),
    .m_arvalid(l_arvalid), .m_arid(l_arid), .m_araddr(l_araddr), .m_arready(l_arready),
    .m_rvalid(l_rvalid), .m_rready(l_rready), .m_rdata(l_rdata), .m_rid(l_rid), .m_rresp(l_rresp), .m_rlast(l_rlast),
    .m_awvalid(l_awvalid), .m_awid(l_awid), .m_awaddr(l_awaddr), .m_awready(l_awready),
    .m_wvalid(l_wvalid), .m_wready(l_wready), .m_bresp(l_bresp), .m_bvalid(l_bvalid), .m_bid(l_bid), .m_bready(l_bready),
    .s0_arvalid(m_arvalid), .s0_arready(1'b1), .s0_rvalid(m_rvalid), .s0_rid(m_rid), .s0_rresp(2'b0), .s0_rdata(m_rdata), .s0_rlast(1'b1), .s0_rready(),
    .s0_awvalid(m_awvalid), .s0_awready(1'b1), .s0_wvalid(), .s0_wready(1'b1), .s0_bresp(2'b0), .s0_bvalid(m_bvalid), .s0_bid(m_bid), .s0_bready(),
    .s1_arvalid(d_arvalid), .s1_arready(d_arready), .s1_rvalid(d_rvalid), .s1_rresp(d_rresp), .s1_rdata(d_rdata), .s1_rlast(d_rlast), .s1_rready(d_rready),
    .s1_awvalid(d_awvalid), .s1_awready(d_awready), .s1_wvalid(d_wvalid), .s1_wready(d_wready), .s1_bresp(d_bresp), .s1_bvalid(d_bvalid), .s1_bready(d_bready));

  wire [63:0] t_insn, t_addr;
  wire [2:0] t_valid, t_exc, t_int;
  wire [4:0] t_cause;
  wire [31:0] t_tval;
  veer_wrapper rvtop(.clk(clk), .rst_l(rst_l), .dbg_rst_l(porst_l), .rst_vec(31'b0), .nmi_int(1'b0), .nmi_vec(31'h77000000), .jtag_id({4'b1, 16'b0, 11'h45}),
    .lsu_axi_awvalid(l_awvalid), .lsu_axi_awready(l_awready), .lsu_axi_awid(l_awid), .lsu_axi_awaddr(l_awaddr), .lsu_axi_awsize(l_awsize),
    .lsu_axi_wvalid(l_wvalid), .lsu_axi_wready(l_wready), .lsu_axi_wdata(l_wdata), .lsu_axi_wstrb(l_wstrb),
    .lsu_axi_bvalid(l_bvalid), .lsu_axi_bready(l_bready), .lsu_axi_bresp(l_bresp), .lsu_axi_bid(l_bid),
    .lsu_axi_arvalid(l_arvalid), .lsu_axi_arready(l_arready), .lsu_axi_arid(l_arid), .lsu_axi_araddr(l_araddr), .lsu_axi_arsize(l_arsize),
    .lsu_axi_rvalid(l_rvalid), .lsu_axi_rready(l_rready), .lsu_axi_rid(l_rid), .lsu_axi_rdata(l_rdata), .lsu_axi_rresp(l_rresp), .lsu_axi_rlast(l_rlast),
    .ifu_axi_awready(1'b1), .ifu_axi_wready(1'b1), .ifu_axi_bvalid(1'b0), .ifu_axi_bresp(2'b0), .ifu_axi_bid(3'b0),
    .ifu_axi_arvalid(i_arvalid), .ifu_axi_arready(1'b1), .ifu_axi_arid(i_arid), .ifu_axi_araddr(i_araddr),
    .ifu_axi_rvalid(i_rvalid), .ifu_axi_rready(i_rready), .ifu_axi_rid(i_rid), .ifu_axi_rdata(i_rdata), .ifu_axi_rresp(2'b0), .ifu_axi_rlast(1'b1),
    .sb_axi_awready(1'b0), .sb_axi_wready(1'b0), .sb_axi_bvalid(1'b0), .sb_axi_bresp(2'b0), .sb_axi_bid(1'b0),
    .sb_axi_arready(1'b0), .sb_axi_rvalid(1'b0), .sb_axi_rid(1'b0), .sb_axi_rdata(64'b0), .sb_axi_rresp(2'b0), .sb_axi_rlast(1'b0),
    .dma_axi_awvalid(d_awvalid), .dma_axi_awready(d_awready), .dma_axi_awid(1'b0), .dma_axi_awaddr(l_awaddr), .dma_axi_awsize(l_awsize),
    .dma_axi_awprot(3'b0), .dma_axi_awlen(8'b0), .dma_axi_awburst(2'b0),
    .dma_axi_wvalid(d_wvalid), .dma_axi_wready(d_wready), .dma_axi_wdata(l_wdata), .dma_axi_wstrb(l_wstrb), .dma_axi_wlast(1'b1),
    .dma_axi_bvalid(d_bvalid), .dma_axi_bready(d_bready), .dma_axi_bresp(d_bresp),
    .dma_axi_arvalid(d_arvalid), .dma_axi_arready(d_arready), .dma_axi_arid(1'b0), .dma_axi_araddr(l_araddr), .dma_axi_arsize(l_arsize),
    .dma_axi_arprot(3'b0), .dma_axi_arlen(8'b0), .dma_axi_arburst(2'b0),
    .dma_axi_rvalid(d_rvalid), .dma_axi_rready(d_rready), .dma_axi_rdata(d_rdata), .dma_axi_rresp(d_rresp), .dma_axi_rlast(d_rlast),
    .timer_int(1'b0), .extintsrc_req(8'b0), .lsu_bus_clk_en(1'b1), .ifu_bus_clk_en(1'b1), .dbg_bus_clk_en(1'b1), .dma_bus_clk_en(1'b1),
    .trace_rv_i_insn_ip(t_insn), .trace_rv_i_address_ip(t_addr), .trace_rv_i_valid_ip(t_valid), .trace_rv_i_exception_ip(t_exc),
    .trace_rv_i_ecause_ip(t_cause), .trace_rv_i_interrupt_ip(t_int), .trace_rv_i_tval_ip(t_tval),
    .jtag_tck(1'b0), .jtag_tms(1'b0), .jtag_tdi(1'b0), .jtag_trst_n(1'b0),
    .mpc_debug_halt_req(1'b0), .mpc_debug_run_req(1'b1), .mpc_reset_run_req(1'b1), .i_cpu_halt_req(1'b0), .i_cpu_run_req(1'b0),
    .scan_mode(1'b0), .mbist_mode(1'b0));

  // signature of the retired instructions and the bus traffic
  reg [173:0] r;
  reg [131:0] b;
  reg [31:0] s;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin r <= 0; b <= 0; s <= 0; end
    else begin
      r <= {t_valid, t_exc, t_int, t_cause, t_tval, t_addr, t_insn};
      b <= {m_awvalid, m_arvalid, i_arvalid, m_rvalid, i_araddr, l_araddr, l_awaddr, l_wdata[31:0] ^ l_wdata[63:32]};
      s <= {s[30:0], s[31] ^ s[21] ^ s[1] ^ s[0]} ^ r[31:0] ^ r[63:32] ^ r[95:64] ^ r[127:96] ^ r[159:128] ^ {18'b0, r[173:160]}
           ^ b[31:0] ^ b[63:32] ^ b[95:64] ^ b[127:96] ^ {28'b0, b[131:128]};
    end
  assign sig = s;
  // console: writes to 0xd0580000; con[8] marks a character
  reg [8:0] c;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) c <= 0; else c <= {m_awvalid && l_awaddr == 32'hd0580000, l_wdata[7:0]};
  assign con = c;
endmodule

// Memory of 256 KB in 64-bit words, with the program as initial contents
module @NAME@_mem #(parameter TAGW = 1) (input clk, input rst_l,
  input arvalid, input [31:0] araddr, input [TAGW-1:0] arid, output reg rvalid, output reg [63:0] rdata, output reg [TAGW-1:0] rid,
  input awvalid, input [31:0] awaddr, input [TAGW-1:0] awid, input [63:0] wdata, input [7:0] wstrb, output reg bvalid, output reg [TAGW-1:0] bid);
  reg [63:0] mem [0:32767];
  reg [63:0] q;
  initial $readmemh("@HEX@", mem);
  always @(posedge clk or negedge rst_l)
    if (!rst_l) begin rvalid <= 0; bvalid <= 0; end
    else begin rvalid <= arvalid; bvalid <= awvalid; end
  always @(posedge clk) begin rid <= arid; bid <= awid; rdata <= q; end
  integer i;
  always @(negedge clk) begin
    if (arvalid) q <= mem[araddr[17:3]];
    for (i = 0; i < 8; i = i + 1)
      if (awvalid && awaddr[31:18] == 0 && wstrb[i]) mem[awaddr[17:3]][8*i +: 8] <= wdata[8*i +: 8];
  end
endmodule
"""


def eh1(a, name="eh1", conf="default"):
    d = fetch("VeeR-EH1")
    out, inc = (os.path.join(ROOT, "build", "rtlmeter", name, x) for x in ("", "inc"))
    os.makedirs(inc, exist_ok=True)
    b, at = bytearray(1 << 18), 0                # the program: bytes at addresses; anything above 256 KB is for other tests
    for x in open(os.path.join(d, "tests", a.test or "cmark", "program.hex")).read().split():
        if x[0] == "@":
            at = int(x[1:], 16)
        else:
            if at < len(b):
                b[at] = int(x, 16)
            at += 1
    b[0x10000:0x10004] = (a.iterations or 1000).to_bytes(4, "little")
    hx = os.path.join(out, "program.hex")
    put(hx, "".join(f"{int.from_bytes(b[i:i + 8], 'little'):016x}\n" for i in range(0, len(b), 8)))
    for f in sources(d, "verilogIncludeFiles") + sources(d, "verilogIncludeFiles", conf)[-2:]:
        put(os.path.join(inc, os.path.basename(f)), open(os.path.join(d, f)).read().replace("`define ASSERT_ON\n", "") + "\n")
    F = [os.path.join(d, f) for f in sources(d) if os.path.basename(f) not in ("tb_top.sv", "ahb_sif.sv")]
    core = os.path.join(out, f"{name}_core.v")
    subprocess.run([gen_ot.fetch_sv2v(), "-DVERILATOR", "-I" + inc] + F + [os.path.join(inc, "axi_lsu_dma_bridge.sv"), "--top=veer_wrapper", "--top=axi_lsu_dma_bridge",
                    "-w", core], check=True)
    put(os.path.join(out, name + ".v"), EH1_TOP.replace("@NAME@", name).replace("@HEX@", hx))
    print(f"{out}: {open(core).read().count(chr(10)):,} lines")


def eh1_asic(a):
    eh1(a, "eh1_asic", "asic")


VORTEX_TOP = """// Generated by tools/gen_rtlmeter.py: Vortex with a program in its memory.
module @NAME@(input clk, input rst_n, output [31:0] sig, output [8:0] con, output done);
  // start: the device registers (entry point, argument) are written while the reset is active
  reg [5:0] n;
  reg reset, dcr_valid;
  reg [11:0] dcr_addr;
  reg [31:0] dcr_data;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) n <= 0; else if (n != 63) n <= n + 1;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin reset <= 1; dcr_valid <= 0; end
    else begin reset <= n < 40; dcr_valid <= n >= 16 && n < 16 + @NDCR@; end
  always @(posedge clk)
    case (n)
@DCRS@      default: {dcr_addr, dcr_data} <= 44'b0;
    endcase

  wire req_valid, req_rw, rsp_ready, busy;
  reg req_ready;
  wire [63:0] req_byteen;
  wire [25:0] req_addr;
  wire [511:0] req_data;
  wire [@TAG@:0] req_tag;
  wire [19:0] v;
  Vortex dut(.clk(clk), .reset(reset), .mem_req_valid(req_valid), .mem_req_rw(req_rw), .mem_req_byteen(req_byteen), .mem_req_addr(req_addr),
    .mem_req_data(req_data), .mem_req_tag(req_tag), .mem_req_ready(req_ready),
    .mem_rsp_valid(v[19]), .mem_rsp_data(g_rsp[19].data), .mem_rsp_tag(g_rsp[19].tag), .mem_rsp_ready(rsp_ready),
    .dcr_wr_valid(dcr_valid), .dcr_wr_addr(dcr_addr), .dcr_wr_data(dcr_data), .busy(busy));

  // Memory: takes a request at the falling edge. Its answer goes through 20 register stages, each of which moves on when the next
  // one is free or moves itself. 512 KB at 0 (data), 512 KB below 0xffff0000 (stacks) and 64 KB at 0x80000000 (program), in lines of 64 bytes
  wire [12:0] stack = req_addr[12:0] + 13'h400;
  wire [14:0] line = !req_addr[25] ? {2'b00, req_addr[12:0]} : req_addr[24] ? {2'b01, stack} : {5'b10000, req_addr[9:0]};
  reg [511:0] mem [0:17407];
  initial $readmemh("@HEX@", mem);
  wire [19:0] rdy;
  reg d_valid;
  reg [511:0] d_data;
  wire [511:0] mask;
  genvar i;
  generate
    for (i = 0; i < 64; i = i + 1) begin : g_mask
      assign mask[8*i +: 8] = {8{req_byteen[i]}};
    end
  endgenerate
  always @(negedge clk) begin
    req_ready <= req_valid && rdy[0];
    d_valid <= req_valid && rdy[0] && !req_rw;
    if (req_valid && rdy[0]) begin
      d_data <= mem[line];
      if (req_rw) mem[line] <= (mem[line] & ~mask) | (req_data & mask);
    end
  end
  generate
    for (i = 0; i < 20; i = i + 1) begin : g_rsp
      reg valid;
      reg [@TAG@:0] tag;
      reg [511:0] data;
      assign v[i] = valid;
      assign rdy[i] = rsp_ready | ~&v[19:i];
      if (i == 0) begin : g_in
        always @(posedge clk) if (reset) {valid, tag, data} <= 0; else if (rdy[0]) {valid, tag, data} <= {d_valid, req_tag, d_data};
      end else begin : g_next
        always @(posedge clk) if (reset) {valid, tag, data} <= 0; else if (rdy[i]) {valid, tag, data} <= {g_rsp[i-1].valid, g_rsp[i-1].tag, g_rsp[i-1].data};
      end
    end
  endgenerate
  // signature of the memory traffic, console (characters written to 0x40, one lane at a time; con[8] marks one), end of the program
  reg [31:0] s, x;
  reg [8:0] c;
  reg [6:0] k;
  integer j;
  always @* begin
    x = {req_valid, req_rw, busy, 3'b0, req_addr} ^ req_byteen[63:32] ^ req_byteen[31:0];
    for (j = 0; j < 16; j = j + 1) x = {x[28:0], x[31:29]} ^ req_data[32*j +: 32];
    c = 0;
    for (k = 0; k < 64; k = k + 1) if (req_byteen[k[5:0]]) c = {1'b1, req_data[8*k +: 8]};
  end
  reg r_busy, r_was;
  reg [31:0] r_x;
  reg [8:0] r_c;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin s <= 0; r_x <= 0; r_c <= 0; r_busy <= 0; r_was <= 0; end
    else begin
      r_x <= req_valid && req_ready ? x : 0;
      r_c <= req_valid && req_ready && req_rw && req_addr == 26'd1 ? c : 0;
      s <= {s[30:0], s[31] ^ s[21] ^ s[1] ^ s[0]} ^ r_x;
      r_busy <= busy && !reset;
      r_was <= !reset && (r_was | r_busy);
    end
  assign sig = s;
  assign con = r_c;
  assign done = r_was & !r_busy;
endmodule
"""


def vortex1(a, name="vortex1", cores=1):
    d = fetch("Vortex")
    out = os.path.join(ROOT, "build", "rtlmeter", name)
    os.makedirs(out, exist_ok=True)
    test = os.path.join(d, "tests", a.test or "sgemm")
    mem = bytearray((0xbaadf00d).to_bytes(4, "little") * (17408 * 16))       # (what RTLMeter's memory holds where nothing is loaded)
    b, i = open(os.path.join(test, "init.bin"), "rb").read(), 0
    while i < len(b):                            # blocks of address, length, contents
        at, n = struct.unpack("<QQ", b[i:i + 16])
        if at >> 31:
            at = (16384 << 6) + (at & 0xffff)
        if at + n > len(mem):
            sys.exit(f"{test}: does not fit into the memory")
        mem[at:at + n] = b[i + 16:i + 16 + n]
        i += 16 + n
    hx = os.path.join(out, "program.hex")
    put(hx, "".join(f"{int.from_bytes(mem[i:i + 64], 'little'):0128x}\n" for i in range(0, len(mem), 64)))
    core = os.path.join(out, f"{name}_core.v")
    subprocess.run([gen_ot.fetch_sv2v(), "-DVERILATOR", "-DXLEN_32=1", "-DFPU_FPNEW=1", "-DNDEBUG=1", "-DNUM_CLUSTERS=1", f"-DNUM_CORES={cores}",
                    "-DNUM_WARPS=4", "-DNUM_THREADS=4", "-I" + os.path.join(d, "src"), "-I" + os.path.join(d, "src", "fpnew")]
                   + [os.path.join(d, f) for f in sources(d) if f != "src/tb.sv"] + ["--top=Vortex", "-w", core], check=True)
    # what sv2v makes of $fatal in functions and generate blocks (cases that do not occur): Yosys refuses it
    put(core, re.sub(r'\n\s*\$display\("Fatal \[[^\n]*\n\s*\$finish\(1\);', "", open(core).read()))
    regs = open(os.path.join(test, "dcrs.bin"), "rb").read()
    regs = [struct.unpack(">II", regs[i:i + 8]) for i in range(0, len(regs), 8)]
    t = VORTEX_TOP
    for k, x in (("NAME", name), ("HEX", hx), ("TAG", re.search(r"output wire \[(\d+):0\] mem_req_tag;", open(core).read())[1]), ("NDCR", str(len(regs))),
                 ("DCRS", "".join(f"      {16 + i}: {{dcr_addr, dcr_data}} <= {{12'h{r:03x}, 32'h{v:08x}}};\n" for i, (r, v) in enumerate(regs)))):
        t = t.replace(f"@{k}@", x)
    put(os.path.join(out, name + ".v"), t)
    print(f"{out}: {open(core).read().count(chr(10)):,} lines")


def vortex4(a):
    vortex1(a, "vortex4", 4)


E906_TOP = """// Generated by tools/gen_rtlmeter.py: XuanTie E906 running CoreMark.
module e906(input clk, input rst_b, output [31:0] sig, output [8:0] con, output uart, output [7:0] gpio);
  wire [32:0] retired;
  wire [66:0] bus;
  soc x_soc(.i_pad_clk(clk), .i_pad_rst_b(rst_b), .i_pad_jtg_trst_b(rst_b), .i_pad_jtg_nrst_b(rst_b), .i_pad_jtg_tclk(1'b0), .i_pad_jtg_tdi(1'b0),
            .i_pad_jtg_tms(1'b1), .i_pad_uart0_sin(1'b1), .o_pad_jtg_tdo(), .o_pad_uart0_sout(uart), .b_pad_gpio_porta(gpio),
            .obs_retired(retired), .obs_bus(bus));
  // signature of the retired instructions and the bus traffic
  reg [32:0] r;
  reg [66:0] b;
  reg [31:0] s;
  always @(posedge clk or negedge rst_b)
    if (!rst_b) begin r <= 0; b <= 0; s <= 0; end
    else begin
      r <= retired;
      b <= bus;
      s <= {s[30:0], s[31] ^ s[21] ^ s[1] ^ s[0]} ^ (r[32] ? r[31:0] : 32'b0) ^ b[31:0] ^ b[63:32] ^ {29'b0, b[66:64]};
    end
  assign sig = s;
  // console: writes to 0x6000fff8; con[8] marks a character (the data follow the address by a cycle)
  reg sel;
  reg [8:0] c;
  always @(posedge clk or negedge rst_b)
    if (!rst_b) begin sel <= 0; c <= 0; end
    else begin
      sel <= bus[66:65] == 2'b10 && bus[64] && bus[63:32] == 32'h6000fff8;
      c <= {sel, sel ? bus[7:0] : 8'b0};
    end
  assign con = c;
endmodule
"""


def e906(a):
    d = fetch("XuanTie-E906")
    out = os.path.join(ROOT, "build", "rtlmeter", "e906")
    os.makedirs(out, exist_ok=True)
    w = [0] * 65536                              # the program: big-endian words, one file for each of the four byte-wide memories
    for ln in open(os.path.join(d, "tests", a.test or "cmark", "case.pat")):
        x = ln.split("//")[0].split()
        if x:
            at = int(x[0][1:], 16)
            for i, v in enumerate(x[1:]):
                w[at + i] = int(v, 16)
    w[0x8000] = int.from_bytes((a.iterations or 1000).to_bytes(4, "little"), "big")
    rom = ""
    for k in range(4):
        put(os.path.join(out, f"ram{k}.hex"), "".join(f"{x >> (24 - 8 * k) & 255:02x}\n" for x in w))
        rom += f"""
module program_ram{k}(input PortAClk, input [15:0] PortAAddr, input [7:0] PortADataIn, input PortAWriteEnable, output reg [7:0] PortADataOut);
  reg [7:0] mem [0:65535];
  initial $readmemh("{os.path.join(out, f'ram{k}.hex')}", mem);
  always @(posedge PortAClk) if (PortAWriteEnable) mem[PortAAddr] <= PortADataIn; else PortADataOut <= mem[PortAAddr];
endmodule
"""
    T = ["`define E906\n`define JTAG_5\n`define IAHB_LITE\n`define DAHB_LITE\n"]           # (in the original test bench)
    for f in sources(d):
        n = os.path.basename(f)
        if n in ("tb.v", "mnt.v", "uart_mnt.v"):
            continue
        t = open(os.path.join(d, f)).read()
        if n in ("gpio.v", "apb.v", "soc.v"):    # GPIO pads: outputs
            t = sub(t, r"\ninout\b", "\noutput", n)
            if n == "gpio.v":
                t = sub(t, r"1'bz", "1'b0", n, 8)
        if n == "iahb_mem_ctrl.v":
            t = sub(t, r"soc_fpga_ram #\(8, IMEM_WIDTH-2\) (ram\d)\(", r"program_\1 \1(", n, 4)
        if n == "cpu_sub_system_ahb.v":
            t = sub(t, r"module cpu_sub_system_ahb\(\n", "module cpu_sub_system_ahb(\n  obs_retired,\n", n)
            t = sub(t, r"\ninput            clk_en;", "\noutput [32:0] obs_retired;\ninput            clk_en;", n)
            t = sub(t, r"\nendmodule", "\nassign obs_retired = {biu_pad_retire, biu_pad_retire_pc};\nendmodule", n)
        if n == "soc.v":
            t = sub(t, r"module soc\(\n", "module soc(\n  obs_retired,\n  obs_bus,\n", n)
            t = sub(t, r"\ninput           i_pad_clk;", "\noutput [32:0] obs_retired;\noutput [66:0] obs_bus;\ninput           i_pad_clk;", n)
            t = sub(t, r"cpu_sub_system_ahb  x_cpu_sub_system_ahb \(", "assign obs_bus = {biu_pad_htrans, biu_pad_hwrite, biu_pad_haddr, biu_pad_hwdata};\n"
                    "cpu_sub_system_ahb  x_cpu_sub_system_ahb (\n  .obs_retired (obs_retired),", n)
        T.append(f"// ---- {n}\n{t}\n")
    T.append(rom)
    put(os.path.join(out, "e906_core.v"), "".join(T))
    put(os.path.join(out, "e906.v"), E906_TOP)
    print(f"{out}: {sum(t.count(chr(10)) for t in T):,} lines")


BP_MESH = """// bsg_mesh_stitch with flat vectors: sv2v translates its packed arrays with the range [S:W] wrongly. W, E, N, S = 0, 1, 2, 3
// (small defaults: Yosys builds every module of a file once with those, too)
module bsg_mesh_stitch #(parameter width_p = 1, parameter x_max_p = 1, parameter y_max_p = 1, parameter nets_p = 1)
  (input [y_max_p*x_max_p*nets_p*4*width_p-1:0] outs_i, output [y_max_p*x_max_p*nets_p*4*width_p-1:0] ins_o,
   input [2*y_max_p*nets_p*width_p-1:0] hor_i, output [2*y_max_p*nets_p*width_p-1:0] hor_o,
   input [2*x_max_p*nets_p*width_p-1:0] ver_i, output [2*x_max_p*nets_p*width_p-1:0] ver_o);
  localparam w = width_p, e = nets_p*4, s = x_max_p*nets_p*4;      // distance of the neighbours to the east and south
  genvar r, c, net;
  for (net = 0; net < nets_p; net=net+1) begin: _n
    for (r = 0; r < y_max_p; r=r+1) begin: _r
      assign hor_o[(r*nets_p+net)*w +: w] = outs_i[(r*s+net*4)*w +: w];
      assign hor_o[((y_max_p+r)*nets_p+net)*w +: w] = outs_i[(r*s+(x_max_p-1)*e+net*4+1)*w +: w];
      for (c = 0; c < x_max_p; c=c+1) begin: _c
        localparam b = r*s + c*e + net*4;
        if (c == 0) assign ins_o[b*w +: w] = hor_i[(r*nets_p+net)*w +: w];
        else assign ins_o[b*w +: w] = outs_i[(b-e+1)*w +: w];
        if (c == x_max_p-1) assign ins_o[(b+1)*w +: w] = hor_i[((y_max_p+r)*nets_p+net)*w +: w];
        else assign ins_o[(b+1)*w +: w] = outs_i[(b+e)*w +: w];
        if (r == 0) assign ins_o[(b+2)*w +: w] = ver_i[(c*nets_p+net)*w +: w];
        else assign ins_o[(b+2)*w +: w] = outs_i[(b-s+3)*w +: w];
        if (r == y_max_p-1) assign ins_o[(b+3)*w +: w] = ver_i[((x_max_p+c)*nets_p+net)*w +: w];
        else assign ins_o[(b+3)*w +: w] = outs_i[(b+s+2)*w +: w];
      end
    end
    for (c = 0; c < x_max_p; c=c+1) begin: _v
      assign ver_o[(c*nets_p+net)*w +: w] = outs_i[(c*e+net*4+2)*w +: w];
      assign ver_o[((x_max_p+c)*nets_p+net)*w +: w] = outs_i[((y_max_p-1)*s+c*e+net*4+3)*w +: w];
    end
  end
endmodule
"""

BP_MATCH = """logic [reg_addr_width_p-1:0] same;
        for (genvar b = 0; b < reg_addr_width_p; b++)
          begin : bits
            if (base_addr_p[i][b] === 1'b0 || base_addr_p[i][b] === 1'b1)
              assign same[b] = reg_addr[b] == base_addr_p[i][b];
            else
              assign same[b] = 1'b1;
          end
        assign addr_match[i] = &same;"""

BP_LOADER = """  // the same writes as a state machine: freeze all cores; their modes and start address; run
  localparam a = 5, b = a + num_core_p, c = b + 5, d = c + 4 * num_core_p, e = d + 5, f = e + num_core_p;
  logic [8:0] n;
  logic wr;
  logic [63:0] core, off, data;
  always_comb
    begin
      wr = 1'b0; core = '0; off = '0; data = '0;
      if (n >= a && n < b)
        begin wr = 1'b1; core = n - a; off = cfg_reg_freeze_gp; data = e_core_status_freeze; end
      else if (n >= c && n < d)
        begin
          wr = 1'b1; core = (n - c) >> 2;
          case ((n - c) & 3)
            0: begin off = cfg_reg_cce_mode_gp; data = e_cce_mode_normal; end
            1: begin off = cfg_reg_icache_mode_gp; data = e_lce_mode_normal; end
            2: begin off = cfg_reg_dcache_mode_gp; data = e_lce_mode_normal; end
            default: begin off = cfg_reg_npc_gp; data = dram_base_addr_gp; end
          endcase
        end
      else if (n >= e && n < f)
        begin wr = 1'b1; core = n - e; off = cfg_reg_freeze_gp; data = e_core_status_run; end
      mem_fwd_header_cast_o = '0;
      mem_fwd_header_cast_o.payload.lce_id = lce_id_i;
      mem_fwd_header_cast_o.payload.src_did = did_i;
      mem_fwd_header_cast_o.addr = cfg_base_addr_gp + (core << core_offset_width_gp) + off;
      mem_fwd_header_cast_o.msg_type.fwd = e_bedrock_mem_wr;
      mem_fwd_header_cast_o.subop = e_bedrock_store;
      mem_fwd_header_cast_o.size = e_bedrock_msg_size_8;
    end
  assign mem_fwd_data_o = data;
  assign mem_fwd_v_o = wr;
  assign mem_rev_ready_and_o = 1'b1;
  assign done_o = n == f;
  always_ff @(posedge clk_i)
    if (reset_i) n <= '0;
    else if (n < f && (!wr || mem_fwd_ready_and_i)) n <= n + 1'b1;
endmodule
"""

BP_HOST = """  // con[8] marks a character (putchar, or that of a core); fin: 1 the program has ended, 2 with an error
  always_ff @(posedge clk_i)
    if (reset_i)
      begin con_o <= '0; fin_o <= '0; end
    else
      begin
        con_o <= {putchar_w_v_li | putch_core_w_v_li, data_lo[7:0] & {8{putchar_w_v_li | putch_core_w_v_li}}};
        if (finish_w_v_li) fin_o <= {|data_lo[7:0], ~|data_lo[7:0]};
      end
  assign data_li[7:6] = '0;
"""

BP_TOP = """// Generated by tools/gen_rtlmeter.py: BlackParrot with 2 x 2 cores running a program.
module @NAME@(input clk, input rst_n, output [31:0] sig, output [8:0] con, output [1:0] fin);
  reg [4:0] n;
  reg reset;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin n <= 0; reset <= 1; end
    else begin
      if (n < 20) n <= n + 1;
      reset <= n < 20;
    end
  wire re, we;
  wire [24:0] ra, wa;
  wire [127:0] wd;
  reg [127:0] rd;
  testbench sys(.dut_clk(clk), .dut_reset(reset), .mem_read(re), .mem_raddr(ra), .mem_rdata(rd), .mem_write(we), .mem_waddr(wa), .mem_wdata(wd),
                .con_o(con), .fin_o(fin));
  // memory (the original has 32 MB) with the program as initial contents
  reg [127:0] mem [0:@LAST@];
  initial $readmemh("@HEX@", mem);
  always @(posedge clk) begin
    if (re) rd <= mem[ra[@HI@:4]];
    if (we) mem[wa[@HI@:4]] <= wd;
  end
  // signature of the memory traffic
  reg [31:0] s, r;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin s <= 0; r <= 0; end
    else begin
      r <= (re ? {7'b0, ra} : 32'b0) ^ (we ? {wa, 7'd1} ^ wd[31:0] ^ wd[63:32] ^ wd[95:64] ^ wd[127:96] : 32'b0);
      s <= {s[30:0], s[31] ^ s[21] ^ s[1] ^ s[0]} ^ r;
    end
  assign sig = s;
endmodule
"""


def wildcards(t):
    """sv2v 0.0.13 writes "a inside {constant with ?}" as ((c ^ (a ^ a)) === (a ^ (c ^ c))) & (... | 1'bx), which only works in a simulator
    with four states. Here it becomes ((a | mask) == value)."""
    def bits(s):
        s = s.strip()
        if s[0] == "{":
            m = re.match(r"\{(\d+) (\{.*\})\}$", s)
            if m:
                return bits(m[2]) * int(m[1])
            out, n, i = "", 0, 1
            for j in range(1, len(s)):
                n += (s[j] == "{") - (s[j] == "}")
                if n < 0 or n == 0 and s[j] == ",":
                    out, i = out + bits(s[i:j]), j + 1
            return out
        n, base, x = re.fullmatch(r"(\d+)'([bh])([\da-fz]+)", s).groups()
        return "".join(("zzzz" if c == "z" else f"{int(c, 16):04b}") if base == "h" else c for c in x).rjust(int(n), "0")[-int(n):]

    def opening(i):                                      # the parenthesis that belongs to the one at i
        n = 0
        while True:
            n += (t[i] in ")]}") - (t[i] in "([{")
            if n == 0:
                return i
            i -= 1

    out, done, i = [], 0, t.find(" | 1'bx)")
    while i >= 0:
        e = i + len(" | 1'bx)")
        b = opening(opening(e - 1) - 4)
        m = re.match(r"\(\((.*?) \^ \((\w+) \^ \2\)\) === ", t[b:e])
        c, x = m[1], m[2]
        if t[b:e] != f"(({c} ^ ({x} ^ {x})) === ({x} ^ ({c} ^ {c}))) & (((({x} ^ {x}) ^ ({c} ^ {c})) === ({c} ^ {c})) | 1'bx)":
            sys.exit(f"an expression of sv2v that this tool does not know: {t[b:e][:200]}")
        v = bits(c)
        out += [t[done:b], f"(({x} | {len(v)}'b{re.sub('[01]', '0', v).replace('z', '1')}) == {len(v)}'b{v.replace('z', '1')})"]
        done, i = e, t.find(" | 1'bx)", e)
    return "".join(out) + t[done:]


def bp4(a):
    d = fetch("BlackParrot")
    out = os.path.join(ROOT, "build", "rtlmeter", "bp4")
    src, words = os.path.join(out, "src"), 1 << 17                  # memory: 2 MB in words of 16 bytes
    os.makedirs(src, exist_ok=True)
    b, at = bytearray(16 * words), 0
    for x in open(os.path.join(d, "tests", a.test or "dhry", "prog.mem")).read().split():
        if x[0] == "@":
            at = int(x[1:], 16)
        else:
            b[at] = int(x, 16)
            at += 1
    b[0x20000:0x20004] = (a.iterations or 1000000).to_bytes(4, "little")
    hx = os.path.join(out, "program.hex")
    put(hx, "".join(f"{int.from_bytes(b[i:i + 16], 'little'):032x}\n" for i in range(0, len(b), 16)))
    mem = """
   , output logic mem_read, output logic [24:0] mem_raddr, input [@W@-1:0] mem_rdata
   , output logic mem_write, output logic [24:0] mem_waddr, output logic [@W@-1:0] mem_wdata"""
    obs = "\n   , output logic [8:0] con_o, output logic [1:0] fin_o"
    con = "".join(f"\n     ,.{x}({x})" for x in ("mem_read", "mem_raddr", "mem_rdata", "mem_write", "mem_waddr", "mem_wdata"))
    P = {   # patches of the test bench: file -> (pattern, replacement)...
        "testbench.sv": ((r"(parameter dram_trace_p +=) 0\n   \);", r"\1 0\n   )\n  (input dut_clk, input dut_reset" + mem.replace("@W@", "l2_fill_width_p") + obs + "\n   );"),
                         (r"\n  bit dut_clk, dut_reset;", ""), (r"\n  bsg_nonsynth_clock_gen\n.*?(?=\n  logic loader_done_lo;)", ""),
                         (r"(\.dma_data_yumi_o\(dma_data_yumi_li\))(?=\n     \);)", r"\1" + con),
                         (r"\n     (\);)\n\n  wire ifverif_en_li.*?\n     \);", r"\n     ,.con_o(con_o)\n     ,.fin_o(fin_o)\n     \1"),
                         (r"`include  \"__rtlmeter_top_include.vh\"", "")),
        "bp_nonsynth_dram.sv": ((r"(output logic \[num_dma_p-1:0\] +dma_data_yumi_o)(?=\n   \);)", r"\1" + mem.replace("@W@", "dma_data_width_p")),
                                (r"\n  localparam mem_size_p = .*?(?=\n  wire \[dma_addr_width_p-1:0\] base_addr)", ""),
                                (r"\n  string mem_file;.*?(?=\n  enum logic)", "")),
        "bp_nonsynth_host.sv": ((r"(input +mem_rev_ready_and_i)(?=\n   \);)", r"\1" + obs),
                                (r"\n  int stdout\[num_core_p\];.*?(?=\n  assign data_li\[0\])", "\n" + BP_HOST)),
        "bp_nonsynth_cfg_loader.sv": ((r"\n  task automatic write_register\(.*", "\n" + BP_LOADER),),
        # (sv2v makes a single 1 of '1 here, and compares with the wildcards of a parameter by means of x)
        "bp_fe_bht.sv": ((r"(is_clear \?) '1 :", r"\1 ~'0 :"),),
        "bp_me_stream_gearbox.sv": ((r"(full_sipop \?) '1 :", r"\1 ~'0 :"), (r"(full_pisop \?) '1 :", r"\1 ~'0 :")),
        "bp_me_bedrock_register.sv": ((r"assign addr_match\[i\] = \(reg_addr inside \{base_addr_p\[i\]\}\);", BP_MATCH),),
        # (no accelerators here, and sv2v refuses the sources of one)
        "bp_cacc_complex.sv": ((r"\n +if \(cac_x_dim_p > 0\)\n +begin: node\n.*?\n +else(?=\n +begin : stub)", ""),),
        "bp_sacc_complex.sv": ((r"\n +if \(sac_x_dim_p>0\)\n +begin : node\n.*?\n +else(?=\n +begin : stub)", ""),)}
    F = []
    for f in sources(d):
        n = os.path.basename(f)
        if n in P:
            t = open(os.path.join(d, f)).read()
            for pat, rep in P[n]:
                t = sub(t, pat, rep, n)
            put(os.path.join(src, n), t)
            F.append(os.path.join(src, n))
        elif n == "bsg_mesh_stitch.sv":
            put(os.path.join(src, n), BP_MESH)
            F.append(os.path.join(src, n))
        elif n == "bsg_wormhole_router.sv" or n.endswith("concentrate_static.sv"):
            # (sv2v takes 32 for $bits of a parameter without a type)
            t = open(os.path.join(d, f)).read().replace("`BSG_INV_PARAM(pattern_els_p)", "bits_p = 32, `BSG_INV_PARAM(pattern_els_p)")
            put(os.path.join(src, n), t.replace("$bits(pattern_els_p)", "bits_p").replace(".pattern_els_p(", ".bits_p(dirs_lp), .pattern_els_p("))
            F.append(os.path.join(src, n))
        elif not re.search(r"nonsynth_(?!pkg)|test_dram|trace_replay|bp_[cs]acc_", n):
            F.append(os.path.join(d, f))
    core = os.path.join(out, "bp4_core.v")
    inc = sorted({"-I" + os.path.dirname(os.path.join(d, f)) for f in sources(d, "verilogIncludeFiles")})
    subprocess.run([gen_ot.fetch_sv2v(), "-DSYNTHESIS", "-DVERILATOR", "-DBP_CFG_FLOWVAR=e_bp_multicore_4_cfg"] + inc + F + ["--top=testbench", "-w", core], check=True)
    # what sv2v makes of $fatal and $error in generate blocks (cases that do not occur): Yosys refuses it
    t = re.sub(r'\n\s*\$display\("Fatal \[[^\n]*\n\s*\$finish\(1\);', "", open(core).read())
    t = re.sub(r'\n\s*initial \$display\("Error \[elaboration\][^\n]*', "", t)
    put(core, wildcards(t).replace("(* full_case, parallel_case *)", ""))
    t = BP_TOP
    for k, x in (("NAME", "bp4"), ("HEX", hx), ("LAST", str(words - 1)), ("HI", str(words.bit_length() + 2))):
        t = t.replace(f"@{k}@", x)
    put(os.path.join(out, "bp4.v"), t)
    print(f"{out}: {open(core).read().count(chr(10)):,} lines")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("design", choices=["c910", "c906", "piton4", "eh1", "eh1_asic", "vortex1", "vortex4", "e906", "bp4"])
    ap.add_argument("--test", help="program of RTLMeter's descriptor (default: cmark; piton4: dhry, vortex*: sgemm)")
    ap.add_argument("--iterations", type=int, help="default: enough for any run (a CoreMark iteration takes 200,000 to 550,000 cycles, one of Dhrystone 250)")
    a = ap.parse_args()
    globals()[a.design](a)


if __name__ == "__main__":
    main()
